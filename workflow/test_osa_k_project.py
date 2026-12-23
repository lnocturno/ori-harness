"""Exercise driver development without a consumer checkout or native tools."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class OsaKProject(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "drivers"
        self.task = self.home / "task"
        self.harness = Path(__file__).resolve().parents[1]
        bindir = self.home / ".local/bin"
        self.env = dict(
            os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
            XDG_STATE_HOME=str(self.home / "state"), XDG_CONFIG_HOME=str(self.home / "config"),
            GIT_CONFIG_NOSYSTEM="1", PATH=f"{bindir}:{os.environ['PATH']}",
        )
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        package = self.root / "osa_k"
        package.mkdir()
        (package / "old.py").touch()
        (self.root / "ruff.toml").write_text('target-version = "py315"\n')
        cli = self.root / "osa-k"
        cli.write_text("#!/usr/bin/env python3\nraise SystemExit(1)\n")
        cli.chmod(0o755)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("worktree", "add", "-q", "--detach", self.task)
        self.command(sys.executable, "-B", self.harness / "install.py", "setup")
        uvx = bindir / "uvx"
        uvx.write_text('#!/bin/sh\necho "$@" > "$HOME/ruff"\nexit "${RUFF_STATUS:-0}"\n')
        uvx.chmod(0o755)
        runner = bindir / "ori-check"
        runner.unlink()
        runner.write_text('#!/bin/sh\nset -eu\n'
                          'test "$1" = --reuse && test "$2" = --base && test "$4" = --ref\n'
                          'test "$(git rev-parse HEAD)" = "$5"\n'
                          'printf "%s %s" "$3" "$5" > "$HOME/checked-range"\n'
                          'exit "${ORI_CHECK_STATUS:-0}"\n')
        runner.chmod(0o755)
        self.workflow("bind", "osa-k", "--branch-prefix", "alice", cwd=self.task)

    def command(self, *args, cwd=None, status=0):
        result = subprocess.run(
            args, cwd=cwd or self.root, env=self.env, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout.strip()

    def git(self, *args, cwd=None):
        return self.command("git", *args, cwd=cwd)

    def workflow(self, *args, **kwargs):
        return json.loads(self.command("ori-workflow", *args, **kwargs))

    def change(self, root, filename, content):
        (root / filename).write_text(content + "\n")
        self.git("add", filename, cwd=root)
        self.git("commit", "-qm", filename, cwd=root)
        return self.git("rev-parse", "HEAD", cwd=root)

    def merge_args(self, base, head):
        self.git("branch", "alice/topic", head)
        return ("merge", "--worktree", self.task, "--branch", "alice/topic",
                "--base", base, "--head", head)

    def test_merge_preserves_a_patch_that_becomes_empty_and_unrelated_branches(self):
        first = self.change(self.task, "first.py", "A = 1")
        head = self.change(self.task, "second.py", "B = 2")
        self.git("branch", "other", first)
        self.git("config", "rebase.updateRefs", "true")
        self.change(self.root, "main.py", "C = 3")
        base = self.change(self.root, "first.py", "A = 1")
        result = self.workflow(*self.merge_args(base, head))
        self.assertEqual((result["before"], result["after"]), (2, 2))
        self.assertEqual(self.git("rev-parse", "main~2"), base)
        self.assertEqual(self.git("rev-parse", "main"), result["head"])
        self.assertEqual(self.git("rev-parse", "other"), first)
        self.assertEqual(self.git("log", "--reverse", "--format=%s", f"{base}..main"),
                         "first.py\nsecond.py")
        self.assertEqual(self.git("rev-list", "--merges", f"{base}..main"), "")
        self.assertFalse(self.git("branch", "--list", "alice/topic"))
        self.assertFalse(self.task.exists())

    def test_squash_keeps_the_target_and_both_topic_changes_in_one_commit(self):
        self.change(self.task, "first.py", "A = 1")
        head = self.change(self.task, "second.py", "B = 2")
        base = self.change(self.root, "main.py", "C = 3")
        message = self.home / "message"
        message.write_text("drivers: add both constants\n")
        result = self.workflow(*self.merge_args(base, head), "--squash", message)
        self.assertEqual((result["before"], result["after"]), (2, 1))
        self.assertEqual(self.git("log", "-1", "--format=%P"), base)
        self.assertEqual(self.git("log", "-1", "--format=%s"), message.read_text().strip())
        self.assertFalse(self.git("branch", "--list", "alice/topic"))
        self.assertEqual(self.git("diff", "--name-only", base, "main"), "first.py\nsecond.py")
        self.assertEqual(self.git("diff", "--name-only", head, "main"), "main.py")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_dirty_target_and_rebase_conflict_keep_both_branches(self):
        head = self.change(self.task, "driver.py", "X = 1")
        base = self.change(self.root, "driver.py", "X = 2")
        args = self.merge_args(base, head)
        local = self.root / "driver.py"
        local.write_text("X = 3\n")
        self.workflow(*args, status=1)
        self.assertEqual(local.read_text(), "X = 3\n")
        self.git("restore", "driver.py")
        self.workflow(*args, status=2)
        self.assertTrue(self.git("ls-files", "-u", cwd=self.task))
        self.assertEqual(self.git("rev-parse", "main"), base)
        self.assertEqual(self.git("rev-parse", "alice/topic"), head)

    def test_failed_check_and_checked_out_source_prevent_fast_forward(self):
        head = self.change(self.task, "driver.py", "X = 1")
        args = self.merge_args(self.base, head)
        self.env["ORI_CHECK_STATUS"] = "1"
        self.workflow(*args, status=1)
        self.env["ORI_CHECK_STATUS"] = "0"
        self.git("worktree", "add", "-q", self.home / "other", "alice/topic")
        self.workflow(*args, status=1)
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("rev-parse", "alice/topic"), head)
        self.assertTrue(self.task.exists())

    def test_merge_rejects_stale_base_and_non_linear_source_before_replay(self):
        self.change(self.task, "driver.py", "X = 1")
        base = self.change(self.root, "main.py", "C = 3")
        self.git("merge", "-q", "--no-ff", "-m", "prior merge", base, cwd=self.task)
        head = self.git("rev-parse", "HEAD", cwd=self.task)
        args = self.merge_args(base, head)
        error = self.workflow(*args, status=1)
        self.assertIn("merge commit", error["errors"][0])
        latest = self.change(self.root, "main.py", "C = 4")
        error = self.workflow(*args, status=1)
        self.assertIn("main moved", error["errors"][0])
        self.assertEqual(self.git("rev-parse", "main"), latest)
        self.assertEqual(self.git("rev-parse", "alice/topic"), head)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.task), head)

    def test_source_moved_after_fast_forward_survives_cleanup(self):
        head = self.change(self.task, "driver.py", "X = 1")
        args = self.merge_args(self.base, head)
        hook = self.root / ".git/hooks/post-merge"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ngit update-ref refs/heads/alice/topic {self.base}\n")
        hook.chmod(0o755)
        error = self.workflow(*args, status=2)
        self.assertIn("fast-forward", error["errors"][0])
        self.assertEqual(self.git("rev-parse", "main"), head)
        self.assertEqual(self.git("rev-parse", "alice/topic"), self.base)
        self.assertTrue(self.task.exists())

    def test_driver_checkout_selects_local_workflows_and_standalone_audit(self):
        setup = self.workflow("check-setup", status=2)
        self.assertEqual(setup["capabilities"],
                         ["check", "dev", "series", "lint", "merge", "review", "publish"])
        self.assertEqual(setup["branch_prefix"], "alice")
        self.assertNotIn("project_dir", setup)
        self.assertEqual(self.git("config", "--local", "harness.project"), "osa-k")
        self.assertNotIn("harness.projectdir", self.git("config", "--local", "--list"))
        report = self.workflow("check-setup", "--all", status=2)
        self.assertEqual(report["projects"], {"osa-k": setup})
        self.assertEqual(setup["base_branch"], "main")
        for name in ("dev", "series", "publish"):
            info = self.workflow("project", "--require", name, cwd=self.task / "osa_k")
            guide = self.harness / "projects/osa-k" / f"{name}.md"
            self.assertEqual(Path(info["guide"]), guide)
        review = self.workflow("project", "--require", "review", cwd=self.task)
        self.assertIs(review["kernel_review"], False)
        self.assertEqual(review["forge"], "github")
        self.assertEqual(review["github_repository"], "lnocturno/osa-k")
        self.assertEqual(Path(review["guide"]), self.harness / "projects/osa-k/review.md")
        self.assertEqual(review["review_language"], "en")
        self.assertEqual(review["report_language"], "en")
        self.assertNotIn("kernel references", str(setup["readiness"]["review"]["errors"]))
        self.workflow("project", "--require", "check")
        registry = json.loads(self.command("ori-audit", "projects", cwd=self.home))
        self.assertEqual(registry["osa-k"], dict(path=str(self.root), ref="main"))
        plan = json.loads(self.command("ori-audit", "plan", "--prompt", "Inspect", cwd=self.task))
        self.assertEqual(plan["repository"], "osa-k")
        self.assertNotIn("profile", plan)
        self.assertEqual(plan["base"], self.base)
        self.assertEqual(plan["context"], {})
        (self.task / "osa-k").chmod(0o644)
        error = self.workflow("check-setup", cwd=self.task, status=2)
        self.assertIn("executable", str(error["errors"]))
        (self.task / "osa-k").unlink()
        self.workflow("project", cwd=self.task, status=2)

    def test_delivery_does_not_run_ruff_or_project_checks(self):
        with (self.task / "osa-k").open("a") as script:
            script.write("# fixture\n")
        (self.task / "osa_k/old.py").unlink()
        (self.task / "osa_k/new.py").write_text("STATUS = 0\n")
        (self.task / "README.md").write_text("Driver usage\n")
        self.git("add", ".", cwd=self.task)
        self.git("commit", "-qm", "update", cwd=self.task)
        head = self.git("rev-parse", "HEAD", cwd=self.task)
        args = ("deliver", "--worktree", self.task, "--branch", "alice/drivers",
                "--base", self.base, "--head", head)
        self.env["ORI_CHECK_STATUS"] = "1"
        self.workflow(*args)
        self.assertFalse((self.home / "ruff").exists())
        self.assertFalse((self.home / "checked-range").exists())
        self.assertFalse(self.task.exists())
        self.assertEqual(self.git("rev-parse", "alice/drivers"), head)
        self.assertEqual(self.git("rev-parse", "main"), self.base)
