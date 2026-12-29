"""Develop the harness in linked worktrees without changing the installed checkout."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.fixture_projects import stub_check


class HarnessProject(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[2]
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "ori-harness"
        bindir = self.home / ".local/bin"
        self.env = dict(
            os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
            XDG_STATE_HOME=str(self.home / "state"), XDG_CONFIG_HOME=str(self.home / "config"),
            GIT_CONFIG_NOSYSTEM="1", PATH=f"{bindir}:{os.environ['PATH']}",
        )
        self.base = self.git("rev-parse", "HEAD", cwd=source)
        self.git("clone", "--shared", "-q", "--no-checkout", source, self.root, cwd=self.home)
        self.git("checkout", "-q", "-B", "main", self.base)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.command(sys.executable, "-B", "install.py", "setup")
        # No network or user cache is needed for the integration test.
        uvx = bindir / "uvx"
        uvx.write_text('#!/bin/sh\necho "$@" > "$HOME/ruff"\nexit "${RUFF_STATUS:-0}"\n')
        uvx.chmod(0o755)
        (self.home / ".agents/skills/ori-series-finish").unlink()
        self.ori("project", "bind", "ori-harness", ".", "--branch-prefix", "alice")

    def command(self, *args, cwd=None, status=0):
        result = subprocess.run(
            args, cwd=cwd or self.root, env=self.env, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def git(self, *args, cwd=None):
        return self.command("git", *args, cwd=cwd).stdout.strip()

    def ori(self, *args, **kwargs):
        return json.loads(self.command("ori", *args, "--json", **kwargs).stdout)

    def task(self, name):
        task = self.home / name
        self.git("worktree", "add", "-q", "--detach", task, self.base)
        return task

    def commit(self, task):
        self.git("add", ".", cwd=task)
        self.git("commit", "-qm", task.name, cwd=task)
        return self.git("rev-parse", "HEAD", cwd=task)

    def deliver(self, task, head, status=0):
        return self.command(
            "ori", "branch", "deliver", "--json", "--worktree", task,
            "--branch", f"alice/{task.name}",
            "--base", self.base, "--head", head, status=status,
        )

    def test_verify_uses_the_named_primary_or_selected_worktree(self):
        task = self.task("topic")
        (task / "change").write_text("committed")
        head = self.commit(task)
        args = ("snapshot", "verify", "--base", self.base, "--head")
        primary = self.ori(*args, self.base, "--allow-empty", "--project", "ori-harness", cwd=task)
        linked = self.ori(*args, head, "--repo", task, cwd=self.home)
        self.assertEqual((primary["head"], linked["head"]), (self.base, head))
        report = ("report", "verify", "--project", "ori-harness", "--ref", head)
        missing = self.ori(*report, cwd=self.home, status=1)
        self.assertIn("no matching check report", missing["errors"][0])
        moved = self.ori(*report, "--branch", "main", cwd=self.home, status=1)
        self.assertIn("local branch moved", moved["errors"][0])

    def test_monitor_policy_is_clone_specific_and_independent_of_autofix(self):
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('[projects.ori-harness]\nrepository = "~/ori-harness"\n'
                          'review = "all"\n')
        profile = self.command("ori", "project", "config", "ori-harness").stdout
        offsets = [len(line) - len(line.removeprefix(key).lstrip())
                   for line in profile.splitlines()
                   for key in ("Repository", "Base branch", "Project checks", "Existing requests")
                   if line.startswith(key)]
        self.assertEqual(len(offsets), 4)
        self.assertEqual(len(set(offsets)), 1)
        task = self.task("topic")
        here = self.ori("project", "config", ".", cwd=task)
        named = self.ori("project", "config", "ori-harness", cwd=self.home)
        self.assertEqual(here["repository"], str(task))
        self.assertEqual(named["repository"], str(self.root))
        row = self.ori("project", "config", cwd=task)["projects"]["ori-harness"]
        for item in (here, named, row):
            self.assertEqual(item["review"], "all")
            self.assertFalse(item["autofix"])
            self.assertFalse(item["review_existing"])
            self.assertEqual(item["ref"], "main")
        self.assertIn("all", self.command("ori", "project", "config").stdout.split())
        config.write_text(config.read_text().replace("~/ori-harness", "~/topic"))
        self.assertEqual(self.ori("project", "config", ".")["review"], "all")
        config.unlink()
        row = self.ori("project", "config")["projects"]["ori-harness"]
        self.assertEqual(row["review"], "off")
        self.assertFalse(row["autofix"])

    def test_one_selector_for_configuration_diagnostics_and_skills(self):
        task = self.task("inspection")
        all_rows = self.ori("project", "config", "--extended", cwd=self.home)["projects"]
        self.assertIn("dev", all_rows["ori-harness"]["capabilities"])
        self.assertIn("Workflows", self.command("ori", "project", "config", "--extended").stdout)
        for selector, root in ((".", task), ("ori-harness", self.root)):
            with self.subTest(selector=selector):
                info = self.ori("project", "config", selector, "--extended", cwd=task)
                doctor = self.ori("project", "doctor", selector, cwd=task, status=1)
                skills = self.ori("project", "skills", selector, cwd=task)
                self.assertEqual(info["repository"], str(root))
                self.assertIn("bin/ori", info["required_files"])
                self.assertEqual(doctor["projects"]["ori-harness"]["repository"], str(root))
                self.assertEqual(skills["project"], info["project"])
                self.assertIn("ori-dev", [s["name"] for s in skills["skills"]])
        self.ori("project", "config", "--require", "dev", status=1)
        for name in ("config", "skills", "doctor"):
            self.ori("project", name, "absent", cwd=self.home, status=1)

    def test_project_help_and_details_distinguish_automation_from_support(self):
        help_text = self.command("ori", "project", cwd=self.home).stdout
        for action in ("config", "skills", "doctor"):
            self.assertIn(action, help_text)
        self.git("remote", "set-url", "origin", "https://u:secret@github.com/org/p.git?q=secret")
        item = self.ori("project", "config", "ori-harness")
        self.assertEqual(item["origin"], "github.com/org/p")
        self.assertNotIn("secret", str(item))
        self.assertEqual(item["project_dir"], str(self.root / "projects/ori-harness"))
        self.assertTrue(item["supports_autofix"])
        self.assertFalse(item["autofix"])
        self.assertIn("harness_lint", item["lint"])
        card = self.command("ori", "project", "config", ".").stdout
        self.assertIn("Automation", card)
        self.assertNotIn("PASS", card)
        self.assertNotIn("secret", card)
        self.assertIn("~/ori-harness", self.command("ori", "project", "config").stdout)

    def test_installed_ori_reports_the_same_project_in_text_and_json(self):
        text = self.command("ori", "project", "config", ".", "--require", "dev").stdout
        data = self.ori("project", "config", ".", "--require", "dev")
        self.assertIn("ori-harness  ·  GitHub", text)
        self.assertIn(str(Path(data["guide"]).relative_to(self.home)), text)
        self.assertIn("Branch prefix alice", " ".join(text.split()))

        # The check skill is missing. Surface the same problem outside any clone.
        text = self.command("ori", "project", "doctor", cwd=self.home, status=1).stdout
        data = self.ori("project", "doctor", cwd=self.home, status=1)
        row = data["projects"]["ori-harness"]
        self.assertIn("Blocked", text)
        self.assertIn("Check", text)
        self.assertIn("ori-series-finish", "".join(text.split()))
        self.assertNotIn(self.base, text)
        issue = next(i for i in row["issues"] if i["requirement"] == "ori-series-finish")
        self.assertEqual(issue["affected"], ["check", "merge", "publish"])

    def test_installed_ori_requires_a_group_and_an_explicit_action(self):
        for args in (("bind",), ("project", "config", ".", "--req", "dev"),
                     ("project", "doctor", "--all"),
                     ("project", "config", ".", "--repo", "."),
                     ("project", "doctor", "--repo", ".")):
            with self.subTest(args=args):
                result = self.ori(*args, status=1)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("ori", result["errors"][0])

    def test_standalone_audit_needs_a_branch_but_no_binding(self):
        repo = self.home / "standalone"
        self.git("init", "-q", "-b", "stable", str(repo))
        self.git("-c", "user.name=Test", "-c", "user.email=t@example.org",
                 "commit", "--allow-empty", "-qm", "base", cwd=repo)
        self.command("ori", "project", "register", "sample", repo, "--ref", "stable")
        self.ori("project", "unbind", "ori-harness")
        row = self.ori("project", "doctor")["projects"]["sample"]
        self.assertTrue(row["audit_only"])
        self.assertTrue(self.ori("project", "config", "sample")["audit_only"])
        self.ori("project", "config", "sample", "--require", "dev", status=2)
        self.assertTrue(self.ori("project", "config")["projects"]["sample"]["audit_only"])
        self.assertEqual(row["capabilities"], [])
        self.assertEqual(row["revision"], self.git("rev-parse", "HEAD", cwd=repo))
        self.ori("project", "doctor", ".", cwd=repo, status=2)
        self.git("branch", "-m", "other", cwd=repo)
        self.ori("project", "doctor", status=1)
        self.git("branch", "-m", "stable", cwd=repo)
        self.git("config", "harness.project", "other", cwd=repo)
        self.ori("project", "doctor", status=1)
        result = self.ori("project", "unbind", "sample", cwd=self.home)
        self.assertTrue(result["unregistered"])
        self.assertFalse(result["unbound"])
        self.assertEqual(self.git("config", "harness.project", cwd=repo), "other")
        self.assertEqual(self.ori("project", "doctor")["projects"], {})
        self.assertFalse((self.home / "state/ori/projects/ori-harness/journal.sqlite3").exists())

    def test_named_plan_matches_the_project_profile_outside_a_checkout(self):
        args = ("check", "plan", "--project", "ori-harness")
        profile = self.ori("project", "config", "ori-harness", cwd=self.home)
        plan = self.ori(*args, "--extended", cwd=self.home)
        self.assertEqual(plan["snapshot"], self.base)
        steps = {step["name"]: step for step in plan["plan"]}
        self.assertEqual(set(steps), {step["name"] for step in profile["checks"]})
        self.assertEqual(steps["lint"]["lint"], profile["lint"])
        self.assertEqual(steps["python"]["argv"], ["make", "test"])
        self.assertNotIn("tools", plan)
        self.assertEqual((plan["base"], plan["changed_files"]), (self.base, 0))
        output = self.command("ori", *args, cwd=self.home).stdout
        for label in ("Empty diff", "Independent stages run in parallel", "Requires"):
            self.assertIn(label, output)
        for label in ("Component", "Executor", "Tools"):
            self.assertNotIn(label, output)
        self.assertTrue(all("argv" not in row for row in self.ori(*args)["plan"]))
        task = self.task("branch")
        local = self.command("ori", "project", "config", ".", cwd=task)
        self.assertIn("ori check plan", local.stdout)
        self.assertNotIn("--project", local.stdout)
        self.assertNotIn("--ref", local.stdout)
        named = self.command("ori", "project", "config", "ori-harness", cwd=self.home)
        self.assertIn("ori check plan --project ori-harness", named.stdout)
        self.assertNotIn("ori osak plan", named.stdout)
        self.assertNotIn("--ref", named.stdout)
        for group in ("check", "osak"):
            dot = self.command("ori", group, "plan", "--project", ".", status=1)
            self.assertIn("omit --project", dot.stderr)
        error = self.command("ori", *args, "--repo", self.root, status=1)
        self.assertIn("--repo", error.stdout)
        self.assertIn("--project", error.stdout)

    def test_readiness_tracks_live_links_across_checkout_updates(self):
        report = self.ori("project", "doctor", "--extended", status=1)
        self.assertEqual(set(report["projects"]), {"ori-harness"})
        self.assertEqual(report["components"]["ori-harness"]["head"], self.base)
        component = report["components"]["osa-k"]
        self.assertEqual(component["state"], "missing")
        self.assertEqual(report["installation"]["dependencies"], "BLOCKED")
        self.assertEqual(report["installation"]["skills"], "BLOCKED")
        self.assertEqual(report["projects"]["ori-harness"]["checks"]["checkout"], "READY")
        self.assertIsNone(component["head"])
        self.assertEqual(component["pin"], self.git("rev-parse", "HEAD:vendor/osa-k"))
        self.assertEqual(report["skills"]["ori-harness"]["missing"], 1)
        harness = report["projects"]["ori-harness"]
        self.assertEqual(harness["readiness"]["check"], "BLOCKED")
        self.assertEqual(harness["review"], "off")
        (self.root / "example").touch()
        updated = self.commit(self.root)
        current = self.ori("project", "doctor", "--extended", status=1)
        self.assertEqual(current["components"]["ori-harness"]["head"], updated)
        self.assertEqual(current["projects"]["ori-harness"]["readiness"], harness["readiness"])

    def test_single_and_all_agree_on_missing_check_skill(self):
        row = self.ori("project", "doctor", status=1)["projects"]["ori-harness"]
        single = self.ori("project", "doctor", "ori-harness", status=1)["projects"]["ori-harness"]
        self.assertEqual(row, single)
        self.assertEqual(single["readiness"]["dev"], "READY")

    def test_missing_series_skill_blocks_merge_without_poisoning_lint(self):
        (self.home / ".agents/skills/ori-series").unlink()
        report = self.ori("project", "doctor", status=1)
        harness = report["projects"]["ori-harness"]
        self.assertEqual(harness["revision"], self.base)
        ready = harness["readiness"]
        issue = next(i for i in harness["issues"] if i["requirement"] == "ori-series")
        self.assertEqual(issue["affected"], ["series", "merge", "publish"])
        for name in issue["affected"]:
            self.assertEqual(ready[name], "BLOCKED")
        for name in ("lint", "dev"):
            self.assertEqual(ready[name], "READY")

    def test_github_review_and_publication_target_the_harness(self):
        task = self.task("topic")
        review = self.ori("project", "config", ".", "--require", "review", cwd=task)
        publish = self.ori("project", "config", ".", "--require", "publish", cwd=task)
        for name, info in (("review", review), ("publish", publish)):
            self.assertEqual(info["forge"], "github")
            self.assertEqual(info["github_repository"], "lnocturno/ori-harness")
            self.assertEqual(Path(info["guide"]),
                             self.root / "projects/ori-harness" / f"{name}.md")
        self.assertEqual(publish["required_check"], "check")
        self.assertEqual(review["review_language"], "en")
        self.assertIs(review["kernel_review"], False)
        self.assertEqual(review["allowed_attributions"],
                         ["introduced", "worsened", "preexisting"])

    def test_two_tasks_share_the_binding_and_deliver_independent_branches(self):
        code, docs = self.task("code"), self.task("docs")
        setup = self.ori("project", "doctor", ".", cwd=code, status=1)["projects"]["ori-harness"]
        self.assertEqual(setup["capabilities"],
                         ["dev", "series", "lint", "check", "merge", "review", "publish"])
        for task, capability in ((code, "dev"), (docs, "series")):
            info = self.ori("project", "config", ".", "--require", capability, cwd=task)
            self.assertEqual(info["project"], "ori-harness")
            self.assertEqual(info["report_language"], "en")
            self.assertEqual(info["branch_prefix"], "alice")
            self.assertEqual(info["base_branch"], "main")
            self.assertEqual(Path(info["guide"]),
                             self.root / "projects/ori-harness" / f"{capability}.md")
        self.ori("project", "config", ".", "--require", "check", cwd=docs)

        (code / "ori/example.py").write_text("EXAMPLE = True\n")
        for entry in ("harness_lint",):
            with (code / "bin" / entry).open("a") as script:
                script.write("# fixture\n")
        with (docs / "README.md").open("a") as readme:
            readme.write("Documentation change.\n")
        tasks = {task: self.commit(task) for task in (code, docs)}
        with ThreadPoolExecutor(max_workers=2) as pool:
            deliveries = [pool.submit(self.deliver, task, head) for task, head in tasks.items()]
            for future in deliveries:
                result = future.result()
                self.assertEqual(json.loads(result.stdout)["status"], "PASS")
                self.assertNotIn("harness_lint", result.stderr)
        for task, head in tasks.items():
            self.assertEqual(self.git("rev-parse", f"alice/{task.name}"), head)
            self.assertFalse(task.exists())
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.home / "ruff").exists())
        self.assertFalse((self.home / "checked-range").exists())

    def test_merge_fast_forwards_the_installed_checkout_and_removes_only_the_topic(self):
        task = self.task("guide")
        (task / "guide.md").write_text("Example\n")
        head = self.commit(task)
        self.git("branch", "alice/guide", head)
        self.git("branch", "other", head)
        stub_check(self.home)
        result = self.ori("branch", "merge", "--worktree", task, "--branch", "alice/guide",
                               "--base", self.base, "--head", head)
        self.assertEqual(result["head"], head)
        self.assertEqual((self.home / "checked-range").read_text(), f"{self.base} {head}")
        self.assertTrue(result["deleted"])
        self.assertFalse(task.exists())
        self.assertEqual(self.git("rev-parse", "main"), head)
        self.assertEqual(self.git("rev-parse", "other"), head)
        self.assertFalse(self.git("branch", "--list", "alice/guide"))
        self.assertEqual((self.root / "guide.md").read_text(), "Example\n")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_merge_advances_populated_gitlink_offline_and_preserves_local_work(self):
        upstream = self.home / "dependency"
        upstream.mkdir()
        self.git("init", "-q", cwd=upstream)
        self.git("config", "user.name", "Test", cwd=upstream)
        self.git("config", "user.email", "test@example.com", cwd=upstream)
        (upstream / "version").write_text("one")
        self.commit(upstream)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", upstream, "dep")
        self.base = self.commit(self.root)
        (upstream / "version").write_text("two")
        revision = self.commit(upstream)
        child = self.root / "dep"
        self.git("fetch", "-q", cwd=child)
        task = self.task("update")
        self.git("update-index", "--cacheinfo", "160000", revision, "dep", cwd=task)
        self.git("commit", "-qm", "update", cwd=task)
        head = self.git("rev-parse", "HEAD", cwd=task)
        self.git("branch", "alice/update", head)
        stub_check(self.home)
        args = ("branch", "merge", "--worktree", task, "--branch", "alice/update",
                "--base", self.base, "--head", head)
        self.ori(*args, status=1)
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.git("checkout", "-q", "--detach", cwd=child)
        (child / "version").write_text("local")
        self.ori(*args, status=1)
        self.assertEqual((child / "version").read_text(), "local")
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        (child / "version").write_text("one")
        self.assertTrue(self.ori(*args)["deleted"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=child), revision)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_updating_the_analyzer_needs_no_consumer_checkout(self):
        from ori.check.bundle import build_runner
        from ori.check.lint import verified_checks
        from projects import description

        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('[projects.unavailable]\nrepository = "~/missing"\n')
        self.git("update-index", "--cacheinfo", "160000", "a" * 40, "vendor/osa-k")
        self.git("commit", "-qm", "Update the analyzer")
        head = self.git("rev-parse", "HEAD")
        project = description("ori-harness")
        runner = build_runner(self.home / "worker", project)
        dest = self.home / "lint"
        dest.mkdir()
        self.env["BUILD_JOBS"] = "2"
        self.command(sys.executable, "-I", runner, "_lint", project.name, self.base, head, dest)
        checks = verified_checks(dest, 0, dict(base=self.base, snapshot=head), project)
        self.assertEqual({row["name"] for row in checks}, {"git diff --check", "harness_lint"})


class HarnessSuites(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.script = self.root / "run_tests.py"
        shutil.copyfile(Path(__file__).resolve().parents[2] / self.script.name, self.script)
        self.cli = self.root / "tests/cli/test_cli.py"
        self.check = self.root / "tests/check/test_check.py"
        for path in (self.cli, self.check):
            path.parent.mkdir(parents=True)
            (path.parent / "__init__.py").touch()
            (path.parent.parent / "__init__.py").touch()
            path.write_text(f"""import unittest
from pathlib import Path

class Example(unittest.TestCase):
    def test_directory(self):
        self.assertEqual(Path.cwd(), Path({str(self.root)!r}))
""")

    def execute(self, jobs=2):
        return subprocess.run([sys.executable, "-B", self.script], cwd=self.root,
                              env=dict(os.environ, BUILD_JOBS=str(jobs)),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=15)

    def test_one_process_includes_both_suites(self):
        run = self.execute(jobs=1)
        self.assertIn("Test processes: 1", run.stdout)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual(run.stdout.count("Ran "), 1)
        self.assertIn("Ran 2 tests", run.stdout)

    def test_cases_in_one_class_can_overlap(self):
        self.cli.write_text("""import os
import time
import unittest
from pathlib import Path

class Example(unittest.TestCase):
    def test_first(self):
        deadline = time.monotonic() + 5
        while not Path("second").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertNotEqual(int(Path("second").read_text()), os.getpid())

    def test_second(self):
        Path("pid").write_text(str(os.getpid()))
        Path("pid").rename("second")
""")
        run = self.execute()
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertIn("Ran 3 tests", run.stdout)
        self.assertLess(run.stdout.index("test_first"), run.stdout.index("test_second"))

    def test_shared_fixtures_run_once(self):
        self.cli.write_text("""import unittest
from pathlib import Path

class Example(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Path("setup").touch(exist_ok=False)

    def test_first(self):
        self.assertTrue(Path("setup").exists())

    def test_second(self):
        self.assertTrue(Path("setup").exists())
""")
        run = self.execute()
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertIn("Ran 3 tests", run.stdout)

    def test_lost_worker_cannot_report_success(self):
        self.check.write_text("""import os
import unittest

class Example(unittest.TestCase):
    def test_exit(self):
        os._exit(0)
""")
        run = self.execute()
        self.assertNotEqual(run.returncode, 0)
        self.assertNotIn("Ran ", run.stdout)

    def test_missing_result_cannot_shrink_the_discovered_total(self):
        with self.check.open("a") as stream:
            stream.write("""
    def run(self, result):
        pass
""")
        run = self.execute()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Incomplete run: 1 of 2 tests", run.stdout)

    def test_invalid_budget_rejected(self):
        for jobs in (0, -1, "invalid"):
            with self.subTest(jobs=jobs):
                run = self.execute(jobs=jobs)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("BUILD_JOBS", run.stdout)

    def test_neither_suite_can_be_empty(self):
        for path in (self.cli, self.check):
            with self.subTest(path=path):
                original = path.read_text()
                path.write_text("")
                run = self.execute()
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("No tests found", run.stdout)
                path.write_text(original)

    def test_failures_and_skips_cannot_pass(self):
        for action in ("fail", "skipTest"):
            with self.subTest(action=action):
                self.check.write_text(f"""import unittest

class Example(unittest.TestCase):
    def test_incomplete(self):
        self.{action}('fixture')
""")
                run = self.execute()
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("Ran 2 tests", run.stdout)
                self.assertIn("test_incomplete", run.stdout)
                self.assertIn("fixture", run.stdout)
                self.assertIn("FAILED (", run.stdout)
