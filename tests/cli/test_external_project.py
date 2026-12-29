"""Exercise a data-only binding through the installed commands in an isolated home."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.fixture_projects import stub_check

MANIFEST = """\
[project]
name = "sample"
base_branch = "trunk"
forge = "local"
capabilities = ["dev", "series", "lint"]

[repository]
required_files = ["README.md"]
required_submodules = []
"""


class ExternalProject(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.directory = self.home / "project notes"
        self.directory.mkdir()
        self.manifest = self.directory / "project.toml"
        self.manifest.write_text(MANIFEST)
        for name in ("dev", "series"):
            (self.directory / f"{name}.md").write_text(f"Sample {name} instructions.\n")
        (self.directory / "setup.py").write_text("raise AssertionError('external Python loaded')")
        self.install = Path(__file__).resolve().parents[2] / "install.py"
        self.env = dict(
            os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
            XDG_STATE_HOME=str(self.home / "state"), XDG_CONFIG_HOME=str(self.home / "config"),
            GIT_CONFIG_NOSYSTEM="1",
            PATH=f"{self.home}/.local/bin:{os.environ['PATH']}",
        )
        self.git("init", "-q", "-b", "trunk")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        (self.repo / "README.md").write_text("Original\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")

    def command(self, *args, cwd=None, status=0):
        result = subprocess.run(args, cwd=cwd or self.repo, env=self.env, capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def git(self, *args, **kwargs):
        return self.command("git", *args, **kwargs).stdout.strip()

    def ori(self, *args, **kwargs):
        return json.loads(self.command("ori", *args, "--json", **kwargs).stdout)

    def test_catalog_distinguishes_project_skills_and_broken_links(self):
        self.manifest.write_text(MANIFEST + '\n[setup]\nskills = ["ori-sample"]\n')
        directory = self.directory / "skills/ori-sample"
        directory.mkdir(parents=True)
        guide = directory / "SKILL.md"
        guide.write_text("---\nname: ori-sample\ndescription: Inspect a sample\n---\n")
        self.command(sys.executable, self.install, "setup", "--project", self.directory)

        def catalog(*args):
            items = self.ori("project", "skills", *args)["skills"]
            return {item["name"]: item for item in items}

        all_skills = catalog()
        own = all_skills["ori-sample"]
        self.assertEqual((own["group"], own["description"]), ("sample", "Inspect a sample"))
        self.assertEqual((own["state"], own["path"]), ("installed", str(guide)))
        self.assertIn("ori-mr-publish", all_skills)
        plain = self.home / "standalone"
        self.git("clone", "-q", str(self.repo), str(plain))
        self.ori("project", "register", "plain", str(plain), "--ref", "trunk")
        self.assertIn("ori-journal-fix", catalog("plain"))
        self.assertNotIn("ori-audit-fix", all_skills)
        for name in ("ori-journal-fix", "ori-journal-triage"):
            self.assertEqual(all_skills[name]["group"], "Journal")
            self.assertEqual(all_skills[name]["state"], "installed")
        view = self.command("ori", "project", "skills").stdout
        self.assertIn("Inspect a sample", view)
        self.assertEqual(view.count("Description"), 1)
        self.assertIn("Project · sample", view)
        self.assertEqual(len({line.index("✓") for line in view.splitlines() if "✓" in line}), 1)
        self.assertIn("Expected source",
                      self.command("ori", "project", "skills", "--extended").stdout)
        link = Path(own["link"])
        link.unlink()
        local = catalog("sample")
        self.assertEqual(catalog("."), local)
        self.assertNotIn("ori-mr-publish", local)
        self.assertTrue(local["ori-dev"]["description"])
        self.assertEqual(local["ori-sample"]["state"], "missing")
        link.symlink_to(self.home)
        self.assertEqual(catalog("sample")["ori-sample"]["state"], "invalid")
        report = self.ori("project", "doctor", "--extended", status=1)
        self.assertEqual(report["skills"]["sample"]["invalid"], 1)
        self.assertEqual(report["projects"]["sample"]["readiness"]["dev"], "READY")

    def test_unavailable_checkout_leaves_other_registrations_visible(self):
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('[projects.other]\nrepository = "~/other"\n')
        listed = self.ori("project", "config", status=2)["projects"]
        self.assertEqual(listed["other"]["repository"], str(self.home / "other"))
        self.assertEqual(listed["sample"]["adapter"], "external")
        text = self.command("ori", "project", "config", status=2).stdout
        self.assertIn("External", text)
        self.assertIn("Unavailable", text)
        self.assertEqual(text.count("Repository"), 1)
        self.assertIn("missing checkout", listed["other"]["error"])
        more = self.ori("project", "config", "--extended", status=2)["projects"]
        self.assertEqual(more["other"], listed["other"])
        self.assertIn("dev", more["sample"]["capabilities"])
        self.assertEqual(self.ori("project", "doctor", "sample")["status"], "PASS")
        other = self.home / "other"
        other.mkdir()
        (other / ".git").write_text("invalid gitfile\n")
        result = self.ori("project", "doctor", status=2)
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["projects"]["other"]["status"], "UNKNOWN")
        self.assertEqual(result["projects"]["sample"]["readiness"]["dev"], "READY")

    def test_doctor_separates_audit_markers_from_development(self):
        self.manifest.write_text(MANIFEST + '\n[audit]\nrequired_files = ["AUDIT.md"]\n')
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        row = self.ori("project", "doctor", "sample")["projects"]["sample"]
        self.assertEqual(row["readiness"]["dev"], "READY")

    def test_setup_checks_configured_primary_before_linking_skills(self):
        self.manifest.write_text(MANIFEST + '\n[setup]\nskills = ["ori-sample"]\n')
        skill = self.directory / "skills/ori-sample"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: ori-sample\ndescription: Sample\n---\n")
        other = self.home / "other"
        self.git("clone", "-q", self.repo, other)
        self.git("remote", "set-url", "origin", "git@github.com:other/sample", cwd=other)
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'[projects.sample]\nrepository = "{self.repo}"\nref = "trunk"\n')
        error = self.command(sys.executable, self.install, "setup", "--project", self.directory,
                             cwd=other, status=1)
        self.assertIn("another repository", error.stderr)
        self.assertFalse((self.home / ".agents/skills/ori-sample").is_symlink())

    def test_setup_uses_external_default_for_configured_primary(self):
        self.git("switch", "--orphan", "main")
        self.git("commit", "--allow-empty", "-qm", "unrelated")
        self.git("switch", "trunk")
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'[projects.sample]\nrepository = "{self.repo}"\n')
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        row = self.ori("project", "doctor", "sample")["projects"]["sample"]
        self.assertEqual((row["ref"], row["revision"]), ("trunk", self.base))

    def test_first_audit_uses_the_bound_adapter_branch(self):
        self.git("config", "harness.project", "sample")
        self.git("config", "harness.projectDir", self.directory)
        self.git("switch", "--orphan", "main")
        (self.repo / "README.md").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "independent")
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'[projects.sample]\nrepository = "{self.repo}"\n')
        error = self.command(sys.executable, self.install.parent / "bin/ori", "audit", "run",
                             "--project", "sample", "--ref", "main", "--prompt", "Inspect",
                             "--executor", "native", status=1)
        self.assertIn("another repository", error.stderr + error.stdout)

    def test_first_origin_survives_removal_of_explicit_configuration(self):
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'[projects.sample]\nrepository = "{self.repo}"\nref = "trunk"\n')
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        self.git("remote", "add", "origin", "git@github.com:org/sample.git")
        self.ori("project", "doctor", "sample")
        config.unlink()
        self.ori("project", "unbind", "sample", self.repo)
        self.ori("project", "bind", self.directory)
        self.ori("project", "doctor", "sample")

    def test_setup_checks_retained_ref_before_relocation(self):
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        self.git("branch", "-m", "stable")
        self.ori("project", "register", "sample", self.repo, "--ref", "stable")
        self.git("switch", "--orphan", "independent")
        (self.repo / "README.md").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "other history")
        moved = self.repo.rename(self.home / "moved")
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'[projects.sample]\nrepository = "{moved}"\n')
        self.command(sys.executable, self.install, "setup", "--project", self.directory, cwd=moved)
        row = self.ori("project", "doctor", "sample", cwd=moved)["projects"]["sample"]
        self.assertEqual((row["repository"], row["ref"]), (str(moved), "stable"))

    def test_doctor_reports_changed_owner_for_bound_project(self):
        self.git("remote", "add", "origin", "git@git.example:team/sample")
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        self.git("remote", "set-url", "origin", "git@git.example:other/sample")
        result = self.ori("project", "doctor", "sample", status=1)
        self.assertIn("another repository", str(result["projects"]["sample"]["issues"]))

    def test_doctor_groups_shared_failures_and_counts_blocked_projects(self):
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        other = self.home / "other"
        self.git("clone", "-q", self.repo, other)
        adapter = shutil.copytree(self.directory, self.home / "other-adapter")
        manifest = MANIFEST.replace("sample", "other").replace(', "lint"', '')
        (adapter / "project.toml").write_text(manifest)
        self.ori("project", "bind", adapter, other)
        (self.home / ".agents/skills/ori-dev").unlink()
        text = self.command("ori", "project", "doctor", status=1).stdout
        self.assertEqual(text.count("ori-dev"), 1)
        self.assertIn("Ready 0 Blocked 2 Unknown 0", " ".join(text.split()))
        self.assertIn("Not checked", text)
        self.assertNotIn("Status", text)
        self.assertIn("—", text)
        (self.home / ".agents/skills/ori-delegate").unlink()
        shared = self.command("ori", "project", "doctor", status=1).stdout
        self.assertEqual(shared.count("ori-delegate"), 1)
        detail = self.command("ori", "project", "doctor", "sample", "--extended", status=1)
        self.assertIn("Blocked", detail.stdout)
        self.assertIn("Installation", detail.stdout)
        self.assertIn("Component", detail.stdout)
        self.assertNotIn(self.base, detail.stdout)

    def test_inventory_lists_only_registered_clones_and_reports_missing_ones(self):
        self.command(sys.executable, self.install, "setup")
        self.assertEqual(self.ori("project", "doctor")["projects"], {})
        self.ori("project", "bind", self.directory)
        self.assertEqual(self.ori("project", "doctor")["projects"],
                         self.ori("project", "doctor", "sample")["projects"])
        self.repo.rename(self.home / "moved")
        report = self.ori("project", "doctor", cwd=self.home, status=1)
        self.assertEqual(list(report["projects"]), ["sample"])
        self.assertEqual(report["projects"]["sample"]["status"], "BLOCKED")

    def test_rebind_moved_clone_and_forget_deleted_checkout(self):
        self.command(sys.executable, self.install, "setup")
        self.ori("project", "bind", self.directory)
        moved = self.repo.rename(self.home / "moved")
        self.ori("project", "bind", self.directory, moved, cwd=self.home)
        row = self.ori("project", "doctor", cwd=self.home)["projects"]["sample"]
        self.assertEqual(row["repository"], str(moved))
        shutil.rmtree(moved)
        result = self.ori("project", "unbind", "sample", cwd=self.home)
        self.assertTrue(result["unregistered"])
        self.assertFalse(result["unbound"])
        self.assertEqual(self.ori("project", "doctor", cwd=self.home)["projects"], {})

    def test_unbind_retains_history_and_rejects_an_unrelated_clone(self):
        self.command(sys.executable, self.install, "setup")
        self.ori("project", "bind", self.directory)
        history = self.home / "state/ori/projects/sample/check"
        history.mkdir(parents=True)
        (history / "evidence").write_text("keep")
        second = self.home / "second"
        self.git("clone", "-q", self.repo, second)
        self.ori("project", "unbind", "sample")
        self.assertEqual(self.ori("project", "config")["projects"], {})

        other = self.home / "other"
        self.git("init", "-q", "-b", "main", other)
        (other / "README.md").write_text("unrelated")
        self.git("add", ".", cwd=other)
        self.git("-c", "user.name=Test", "-c", "user.email=t@example.org",
                 "commit", "-qm", "unrelated history", cwd=other)
        for action, project in (("register", "sample"), ("bind", self.directory)):
            error = self.ori("project", action, project, other, status=2)
            self.assertIn("another repository", error["errors"][0])
        self.manifest.write_text(MANIFEST + '\n[setup]\nskills = ["ori-sample"]\n')
        skill = self.directory / "skills/ori-sample"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: ori-sample\ndescription: Sample\n---\n")
        error = self.command(sys.executable, self.install, "setup", "--project", self.directory,
                             cwd=other, status=1)
        self.assertIn("another repository", error.stderr)
        self.assertFalse((self.home / ".agents/skills/ori-sample").is_symlink())
        self.assertNotIn("harness.", self.git("config", "--local", "--list", cwd=other))
        self.ori("project", "bind", self.directory, second)
        self.assertEqual(self.ori("project", "config", "sample")["repository"], str(second))
        self.assertEqual((history / "evidence").read_text(), "keep")

    def test_unbind_one_clone_even_when_adapter_is_gone(self):
        self.command(sys.executable, self.install, "setup")
        self.ori("project", "bind", self.directory, "--branch-prefix", "team")
        self.git("config", "harness.other", "keep")
        second = self.home / "second"
        self.git("clone", "-q", str(self.repo), str(second))
        self.ori("project", "unbind", "sample", second, status=2)
        self.ori("project", "bind", self.directory, second)
        self.assertFalse(self.ori("project", "config", ".", cwd=second)["registered"])
        self.assertFalse(self.ori("project", "unbind", "sample", second)["unregistered"])
        row = self.ori("project", "doctor")["projects"]["sample"]
        self.assertEqual(row["repository"], str(self.repo))
        task = self.home / "linked"
        self.git("worktree", "add", "-q", "--detach", task)
        self.manifest.unlink()
        self.ori("project", "unbind", "wrong", task, status=2)
        result = self.ori("project", "unbind", "sample", task)
        self.assertTrue(result["unregistered"] and result["unbound"])
        self.assertEqual(self.git("config", "--local", "--get-regexp", "^harness[.]"),
                         "harness.other keep")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=task), self.base)
        self.assertEqual(self.ori("project", "doctor")["projects"], {})

    def test_monitor_requires_a_review_binding_and_explicit_config_is_preserved(self):
        self.command(sys.executable, self.install, "setup")
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        text = '[projects.sample]\nrepository = "~/repo"\nref = "trunk"\nreview = "others"\n'
        config.write_text(text)
        self.ori("project", "doctor", status=1)
        self.ori("project", "bind", self.directory)
        report = self.ori("project", "doctor", status=1)
        self.assertIn("review", report["projects"]["sample"]["issues"][0]["detail"])
        self.ori("project", "unbind", "sample", status=2)
        self.assertEqual(config.read_text(), text)
        self.assertEqual(self.git("config", "harness.project"), "sample")
        config.unlink()
        self.ori("project", "unbind", "sample", self.repo)

    def test_registry_collision_precedes_git_changes(self):
        self.command(sys.executable, self.install, "setup")
        self.command("ori", "project", "register", "other", self.repo, "--ref", "trunk")
        failure = self.ori("project", "bind", self.directory, status=2)
        self.assertIn("unbind other", failure["errors"][0])
        self.assertNotIn("harness.", self.git("config", "--local", "--list"))
        self.ori("project", "unbind", "other")
        self.ori("project", "bind", self.directory)

    def test_embedded_clone_cannot_take_over_the_registered_project(self):
        self.command(sys.executable, self.install, "setup")
        parent = self.home / "parent"
        self.git("init", "-q", str(parent))
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q",
                 str(self.repo), "nested", cwd=parent)
        embedded = parent / "nested"
        self.ori("project", "bind", self.directory, cwd=embedded)
        self.assertEqual(self.ori("project", "config", ".", cwd=embedded)["project"], "sample")
        self.assertNotIn("sample", self.ori("project", "config")["projects"])
        result = subprocess.run(["ori", "audit", "plan", "--prompt", "Check title"], cwd=embedded,
                                env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unregistered project: sample", result.stderr)
        self.ori("project", "bind", self.directory)
        registry = self.ori("project", "config", cwd=embedded)["projects"]
        self.assertEqual(registry["sample"]["repository"], str(self.repo))
        plan = self.command("ori", "audit", "plan", "--prompt", "Check title", cwd=embedded)
        self.assertEqual(json.loads(plan.stdout)["base"], self.base)

    def test_external_guides_delivery_and_series_in_linked_worktrees(self):
        task = self.home / "task"
        self.git("worktree", "add", "-q", "--detach", task)
        self.command(sys.executable, self.install, "setup")
        info = self.ori("project", "bind", "./project notes", task, "--branch-prefix", "team",
                             cwd=self.home)
        self.assertEqual(info["project_dir"], str(self.directory))
        self.assertEqual(self.git("config", "--local", "harness.project"), "sample")
        self.assertEqual(self.git("config", "--local", "harness.projectDir"), str(self.directory))
        self.assertEqual(self.ori("project", "doctor")["status"], "PASS")
        for cwd, capability in ((task, "dev"), (self.repo, "series")):
            answer = self.ori("project", "config", ".", "--require", capability, cwd=cwd)
            self.assertEqual(answer["guide"], str(self.directory / f"{capability}.md"))
            self.assertEqual(answer["branch_prefix"], "team")
        self.ori("project", "config", ".", "--require", "check", status=2)

        # Both delivery paths must leave the check suite to series finalization.
        self.manifest.write_text(MANIFEST + '\n[lint.scripts]\nstyle = "style"\n')
        calls = self.home / "lint-calls"
        script = task / "style"
        script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(calls))}\nexit 1\n")
        script.chmod(0o755)
        self.git("add", "style", cwd=task)
        deliver = ("branch", "deliver", "--worktree", task, "--branch", "team/edit",
                   "--base", self.base)
        readme = task / "README.md"
        readme.write_text("New text  \n")
        self.git("commit", "-qam", "edit", cwd=task)
        readme.write_text("New text\n")
        self.git("commit", "-qam", "fix whitespace", cwd=task)
        head = self.git("rev-parse", "HEAD", cwd=task)
        self.ori(*deliver, "--head", head)
        self.assertFalse(task.exists())
        self.git("worktree", "add", "-q", "--detach", task, head)
        self.git("reset", "--soft", self.base, cwd=task)
        self.git("commit", "-qm", "edit text", cwd=task)
        tip = self.git("rev-parse", "HEAD", cwd=task)
        report = self.ori("branch", "rewrite", "--worktree", task, "--branch", "team/edit",
                               "--base", self.base, "--original", head, "--head", tip)
        self.assertEqual((report["before"], report["after"]), (2, 1))
        self.assertEqual(report["tree"], self.git("rev-parse", head + "^{tree}"))
        self.assertEqual(self.git("rev-parse", "team/edit"), tip)
        self.assertFalse(calls.exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse(task.exists())

    def test_merge_requires_opt_in_and_targets_the_declared_branch(self):
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        self.ori("project", "config", ".", "--require", "merge", status=2)
        stub_check(self.home)
        self.manifest.write_text(MANIFEST.replace('"lint"', '"lint", "merge", "check"')
                                 + '\n[check.commands.python]\nargv=["make", "test"]\n')
        merge = self.ori("project", "config", ".", "--require", "merge")
        self.assertEqual(merge["base_branch"], "trunk")
        task = self.home / "task"
        self.git("worktree", "add", "-q", "--detach", task)
        (task / "README.md").write_text("New text\n")
        self.git("commit", "-qam", "edit", cwd=task)
        head = self.git("rev-parse", "HEAD", cwd=task)
        self.git("branch", "team/edit", head)
        report = self.ori("branch", "merge", "--worktree", task, "--branch", "team/edit",
                               "--base", self.base, "--head", head)
        self.assertEqual(report["target"], "trunk")
        self.assertEqual(self.git("rev-parse", "trunk"), head)
        self.assertFalse(self.git("branch", "--list", "team/edit"))
        self.assertFalse(task.exists())

    def test_setup_checks_tools_in_path_without_importing_external_code(self):
        self.manifest.write_text(MANIFEST + '\n[setup]\ntools = ["sample-helper"]\n')
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        row = self.ori("project", "doctor", status=1)["projects"]["sample"]
        self.assertIn("sample-helper: missing from PATH", [i["detail"] for i in row["issues"]])
        helper = self.home / ".local/bin/sample-helper"
        helper.write_text("#!/bin/sh\nexit 1\n")
        helper.chmod(0o755)
        self.assertEqual(self.ori("project", "doctor")["status"], "PASS")

    def test_configured_lint_reads_the_manifest_and_runs_checkout_files(self):
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        self.manifest.write_text(MANIFEST.replace('"lint"', '"lint", "check"') + """
[check.commands.python]
argv = ["make", "test"]
[lint]
tools = ["style-tool"]
[lint.scripts]
style = "tools/check style"
[lint.ruff]
version = "0.17.7"
config = "ruff.toml"
include = ["tools/cli-*"]
""")
        script = self.repo / "tools/check style"
        script.parent.mkdir()
        script.write_text('#!/bin/sh\nexit 1\n')
        uvx = self.home / ".local/bin/uvx"
        uvx.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/ruff"\n')
        uvx.chmod(0o755)
        row = self.ori("project", "doctor", status=1)["projects"]["sample"]
        problems = [i["detail"] for i in row["issues"]]
        self.assertTrue(any("tools/check style" in error for error in problems))
        self.assertTrue(any("ruff.toml" in error for error in problems))
        script.chmod(0o755)
        (self.repo / "ruff.toml").touch()
        row = self.ori("project", "doctor", status=1)["projects"]["sample"]
        self.assertEqual(row["readiness"]["lint"], "READY")
        for path in ("app.py", "tools/cli-foo", "tools/cli-bar.py", "tools/example"):
            (self.repo / path).touch()
        self.git("add", ".")
        self.git("commit", "-qm", "add sources")
        from ori.check.bundle import build_runner
        from ori.check.lint import verified_checks
        from ori.check.project import bound_project

        head = self.git("rev-parse", "HEAD")
        project = bound_project(self.repo, head)
        self.assertEqual(project.checks.lint_tools, ("style-tool", "uvx"))
        runner = build_runner(self.home / "worker", project)
        dest = self.home / "lint"
        dest.mkdir()
        self.env["BUILD_JOBS"] = "2"
        self.command(sys.executable, "-I", runner, "_lint", "sample",
                     self.base, head, dest, status=1)
        checks = verified_checks(dest, 1, dict(base=self.base, snapshot=head), project)
        self.assertEqual([c["name"] for c in checks if c["exit_code"]], ["style"])
        args = (self.home / "ruff").read_text().splitlines()
        self.assertIn("ruff==0.17.7", args)
        self.assertEqual(args[args.index("--") + 1:],
                         ["app.py", "tools/cli-bar.py", "tools/cli-foo"])

    def test_installer_and_audit_use_the_bound_directory(self):
        preview = self.command(sys.executable, self.install, "check-setup",
                               "--project", self.directory, status=1)
        self.assertIn(shlex.join(["ori", "project", "bind", str(self.directory), str(self.repo)]),
                      preview.stdout)
        self.assertNotIn("harness.project", self.git("config", "--local", "--list"))
        self.command(sys.executable, self.install, "setup", "--project", self.directory)
        self.ori("project", "bind", self.directory)
        self.assertIn(str(self.directory),
                      self.command(sys.executable, self.install, "check-setup").stdout)
        registry = self.ori("project", "config")["projects"]
        self.assertEqual(registry["sample"]["repository"], str(self.repo))
        self.assertEqual(registry["sample"]["ref"], "trunk")
        plan = ("ori", "audit", "plan", "--project", "sample", "--prompt", "Read the documentation")
        self.assertEqual(json.loads(self.command(*plan).stdout)["base"], self.base)
        self.git("rm", "-q", "README.md")
        self.git("commit", "-qm", "remove marker")
        self.assertIn("README.md", self.command(*plan, status=1).stderr)
        self.ori("project", "config", ".", status=2)

    def test_reject_ambiguous_or_incomplete_external_bindings(self):
        self.command(sys.executable, self.install, "setup")
        check = MANIFEST.replace('"dev"', '"check"') + "\n[check]\n"
        for data, reason in (
            (MANIFEST.replace("[project]", '[project]\nreport_language = "xx"'),
             "project.report_language"),
            (check + 'unittest = ["make"]', "invalid [check]"),
            (check + 'commands.check.argv = ["make"]', "reserved check name"),
            (check + 'commands.unit.argv = "make test"', "argument list"),
            (check + 'commands.unit.argv = []', "argument list"),
            (check + 'commands.unit = {argv=["make"], tools=["../make"]}', "tools"),
            (check + 'config_dir = "scripts"', "named tables"),
            (check + 'commands.unit.argv = ["make"]\nconfig_dir = "../sibling"', "relative"),
            (check + 'analyzers = true\nexclude = ["sparse"]', "invalid"),
            (check + 'analyzers = true\nunknown = 1', "invalid [check]"),
            (MANIFEST.replace("sample", "ori-harness"), "reserved"),
            (MANIFEST.replace("sample", "osa-k"), "reserved"),
            (MANIFEST.replace('"lint"', '"check"'), "[check]"),
            (MANIFEST.replace("README.md", "missing"), "missing"),
            (MANIFEST.replace('"series"', '"merge"'), "require series"),
            (MANIFEST + '\n[setup]\ntools = ["bin/tool"]', "setup.tools"),
            (MANIFEST + '\n[setup]\nexecutables = ["../run"]', "setup.executables"),
            (MANIFEST + '\n[setup]\nkernel_checkpatch = true', "[setup]"),
            (MANIFEST + '\n[setup]\nunknown = true', "[setup]"),
            (MANIFEST + '\n[lint]\ncheckpatch = true\n[lint.diff_scripts]\ncheckpatch = "run"',
             "unsupported"),
            (MANIFEST + "\n[lint]\nunlisted = true", "unsupported"),
            (MANIFEST + '\n[lint]\ntools = ["/local/tool"]', "lint.tools"),
            (MANIFEST + '\n[lint.scripts]\nstyle = "../style"', "relative"),
            (MANIFEST + '\n[lint.diff_scripts]\nstyle = "/tmp/style"', "relative"),
            (MANIFEST + '\n[lint.scripts]\nx = "a"\n[lint.diff_scripts]\nx = "b"', "duplicate"),
            (MANIFEST + '\n[lint.ruff]\nconfig = "/tmp/config"', "relative"),
            (MANIFEST + '\n[lint.ruff]\nversion = "latest"', "version"),
            (MANIFEST + '\n[lint.ruff]\ninclude = "*.py"', "include"),
            (MANIFEST + "\n[lint.ruff]\nunknown = true", "lint.ruff"),
        ):
            with self.subTest(reason=reason):
                self.manifest.write_text(data)
                result = self.ori("project", "bind", self.directory, status=2)
                self.assertIn(reason, result["errors"][0])
        self.assertNotIn("harness.project", self.git("config", "--local", "--list"))
        self.manifest.write_text(MANIFEST)
        self.ori("project", "bind", self.directory)
        other = self.home / "another"
        shutil.copytree(self.directory, other)
        self.ori("project", "bind", other, status=2)
        self.ori("project", "bind", "ori-harness", status=2)
        self.manifest.write_text(MANIFEST.replace("sample", "renamed"))
        self.ori("project", "config", ".", status=2)
        self.manifest.unlink()
        self.ori("project", "config", ".", status=2)
        self.assertEqual(self.git("config", "--local", "harness.projectDir"), str(self.directory))

    def test_gitlab_guides_are_read_in_place(self):
        data = MANIFEST.replace('"local"', '"gitlab"').replace('"dev"', '"publish", "review"')
        self.manifest.write_text(
            data.replace('"lint"', '"lint", "check"') + '\n[check.commands.unit]\nargv=["make"]'
            + '\n[review]\nlanguage = "ru"\n'
        )
        self.command(sys.executable, self.install, "setup")
        error = self.ori("project", "bind", self.directory, status=2)
        self.assertIn("publish.md", error["errors"][0])
        (self.directory / "publish.md").touch()
        error = self.ori("project", "bind", self.directory, status=2)
        self.assertIn("review.md", error["errors"][0])
        guide = self.directory / "review.md"
        guide.write_text("   ")
        error = self.ori("project", "bind", self.directory, status=2)
        self.assertIn("nonempty", error["errors"][0])
        guide.write_text("Review the sample application.")
        self.ori("project", "bind", self.directory)
        for capability in ("publish", "review"):
            result = self.ori("project", "config", ".", "--require", capability)
            self.assertEqual(result["guide"], str(self.directory / f"{capability}.md"))

    def test_no_extension_can_be_bound_from_any_product_worktree(self):
        self.command(sys.executable, self.install, "setup")
        task = self.home / "linked"
        self.git("worktree", "add", "-q", "--detach", task)
        for checkout in (self.repo, task):
            nested = shutil.copytree(self.directory, checkout / "policy")
            error = self.ori("project", "bind", nested, status=2)
            self.assertIn("outside the checkout", error["errors"][0])
        self.assertNotIn("harness.project", self.git("config", "--local", "--list"))

    def test_named_clone_requires_explicit_directory_and_preserves_its_branch_prefix(self):
        self.command(sys.executable, self.install, "setup")
        self.git("config", "harness.project", "sample")
        self.git("config", "harness.branchPrefix", "team")
        self.ori("project", "config", ".", status=2)
        self.ori("project", "bind", self.directory)
        self.assertEqual(self.ori("project", "config", ".")["branch_prefix"], "team")
        self.assertEqual(self.git("config", "harness.projectDir"), str(self.directory))
