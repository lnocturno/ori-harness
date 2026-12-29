"""Mainline SCST integration, without native analyzers or a SCST installation."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ori.check.bundle import build_runner
from ori.project.installation import ROOT as HARNESS
from projects import description

SCST = description("scst")
POLICY = HARNESS / "projects/scst"
lint = SCST.lint_adapter.sources


class Checkout(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "scst"
        self.root.mkdir()
        self.task = self.home / "task"
        self.calls = self.home / "calls"
        self.env = dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"),
                        XDG_STATE_HOME=str(self.home / "state"), GIT_CONFIG_NOSYSTEM="1",
                        CALLS=str(self.calls),
                        PATH=str(self.home) + os.pathsep + os.environ["PATH"])
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        for name in ("Makefile", ".conform.yaml", "scst/include/scst.h",
                     "scripts/policy/project.json"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("worktree", "add", "-q", "--detach", self.task)
        self.project("bind", "scst", "--branch-prefix", "3.11/alice")
        self.tool("conform", """
test "$1" = enforce && test "$2" = --commit-msg-file || exit 2
head -1 "$3" >> "$CALLS"
! grep -q '^bad' "$3"
""")
        self.git("config", "scst.conform", "/workstation/only/conform")

    def tool(self, name, body):
        path = self.home / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)
        return path

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.root,
                                       env=self.env, text=True).strip()

    def project(self, *args, cwd=None, status=0):
        result = subprocess.run(
            [sys.executable, "-B", HARNESS / "bin/ori", "project", *args, "--json"],
            cwd=cwd or self.root, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def patch(self, subject, name="README", content=None):
        path = self.task / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content or subject + "\n")
        self.git("add", ".", cwd=self.task)
        self.git("commit", "-qm", subject, cwd=self.task)
        return self.git("rev-parse", "HEAD", cwd=self.task)

    def test_installed_skills_and_commands_use_the_scst_policy(self):
        bindir = self.home / ".local/bin"
        bindir.mkdir(parents=True)
        (bindir / "python3").symlink_to(sys.executable)
        env = dict(self.env, CODEX_HOME=str(self.home / "codex"), PYTHONPATH="",
                   PATH=str(bindir) + os.pathsep + os.defpath, GIT_ALLOW_PROTOCOL="file")
        install = [sys.executable, "-B", HARNESS / "install.py", "setup"]
        subprocess.run(install, cwd=self.home, env=env, capture_output=True, check=True)
        self.assertFalse(list((self.home / ".agents/skills").glob("ori-scst-*")))
        subprocess.run([*install, "--project", "scst", "--repo", self.root],
                       cwd=self.home, env=env, capture_output=True, check=True)
        for skill in ("ori-scst-kernel-update", "ori-scst-qla2xxx-update"):
            link = self.home / ".agents/skills" / skill
            self.assertEqual(link.resolve(strict=True), POLICY / "skills" / skill)
        self.assertEqual(self.git("config", "harness.branchPrefix"), "3.11/alice")

        # Plan through the installed launcher without contacting a worker.
        plan = json.loads(subprocess.check_output(
            [bindir / "ori", "check", "plan", "--ref", "HEAD", "--json"],
            env=env, cwd=self.root / "scst",
        ))
        self.assertEqual((plan["project"], plan["snapshot"], plan["scope"]),
                         ("scst", self.base, "check"))
        self.assertEqual({row["name"]: row["after"] for row in plan["plan"]}, {
            "kunit-build": None, "kunit-run": "kunit-build", "lint": None,
            "checkpatch": None, "userspace": None,
        })

    def test_plan_selects_primary_head_or_worktree_contents(self):
        def plan(*args, cwd=self.task):
            data = subprocess.check_output(
                [sys.executable, "-B", HARNESS / "bin/ori", "check", "plan", *args, "--json"],
                cwd=cwd, env=self.env,
            )
            return json.loads(data)

        self.git("switch", "-qc", "topic", cwd=self.task)
        head = self.patch("committed")
        (self.root / "primary").touch()
        (self.task / "extra").touch()
        named = plan("--project", "scst")
        self.assertEqual((named["ref"], named["branch"], named["snapshot"]),
                         ("HEAD", "master", self.base))
        self.assertEqual(named["changed_files"], 0)
        local = plan()
        self.assertIsNone(local["ref"])
        self.assertEqual((local["branch"], local["head"], local["changed_files"]),
                         ("topic", head, 2))
        self.assertNotEqual(local["snapshot"], head)
        self.assertEqual(plan("--repo", self.task, cwd=self.home), local)
        pinned = plan("--repo", self.task, "--ref", "HEAD", cwd=self.home)
        self.assertEqual((pinned["snapshot"], pinned["changed_files"]), (head, 1))
        selected = plan("--project", "scst", "--ref", "topic", "--base", "master")
        self.assertEqual((selected["ref"], selected["head"], selected["snapshot"]),
                         ("topic", head, head))
        self.assertEqual((selected["base_ref"], selected["base"]), ("master", self.base))
        view = subprocess.check_output(
            [sys.executable, "-B", HARNESS / "bin/ori", "check", "plan"],
            cwd=self.task, env=self.env, text=True,
        )
        self.assertIn(f"Worktree  topic  {head[:8]}", view)
        self.assertIn("includes local changes", view)
        self.assertNotIn(local["snapshot"][:8], view)

    def test_project_links_and_selected_scan_preview(self):
        rules = self.root / "scripts/policy"
        (rules / "checkpatch").mkdir()
        (rules / "project.json").write_text(json.dumps(dict(
            version=1, name="scst", analyzers=["checkpatch"], scopes=dict(src=["scst"]))))
        (rules / "checkpatch/config.json").write_text(json.dumps(dict(
            scope="src", coverage="Module sources", strict=True, max_line_length=100)))
        self.git("add", ".")
        self.git("commit", "-qm", "enable source checks")

        def output(*args):
            return subprocess.check_output([sys.executable, "-B", HARNESS / "bin/ori", *args],
                                           cwd=self.root, env=self.env, text=True)

        card = output("project", "config", ".")
        for command in ("check", "osak"):
            self.assertIn(f"ori {command} plan", card)
        named = output("project", "config", "scst")
        self.assertIn("ori osak plan --project scst", named)
        self.assertNotIn("--ref", card + named)
        (self.root / "extra").touch()
        args = ("osak", "plan", "--project", "scst", "--only", "checkpatch")
        result = json.loads(output(*args, "--extended", "--json"))
        self.assertEqual((result["scope"], result["config"]), ("selected", "scripts/policy"))
        self.assertEqual((result["ref"], result["snapshot"]),
                         ("HEAD", self.git("rev-parse", "HEAD")))
        local = json.loads(output("osak", "plan", "--json"))
        self.assertIsNone(local["ref"])
        self.assertNotEqual(local["snapshot"], result["snapshot"])
        step, = result["plan"]
        self.assertEqual((step["name"], step["max_jobs"]), ("checkpatch", 1))
        self.assertNotIn("max_jobs", json.loads(output(*args, "--json"))["plan"][0])
        view = output(*args, "--extended")
        self.assertIn(step["action"], view)
        self.assertIn("Tracked sources", view)
        self.assertNotIn("analyzer-build", view)

    def test_personal_reports_leave_public_feedback_in_english(self):
        info = self.project("config", ".", "--require", "review")
        self.assertEqual(info["report_language"], "en")
        self.assertNotIn("project_dir", info)
        config = self.home / "config/ori-harness/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('report_language = "ru"\n')
        for action in ("dev", "series", "publish", "review"):
            info = self.project("config", ".", "--require", action, cwd=self.task)
            self.assertEqual(info["report_language"], "ru")
        self.assertEqual(info["review_language"], "en")
        self.assertEqual(info["github_repository"], "SCST-project/scst")

    def test_project_guides_and_publication_target(self):
        for name in ("dev", "series", "publish"):
            project = self.project("config", ".", "--require", name, cwd=self.task)
            self.assertEqual(project["base_branch"], "master")
            self.assertEqual(project["branch_prefix"], "3.11/alice")
            self.assertEqual(Path(project["guide"]), POLICY / (name + ".md"))
        self.assertEqual(set(SCST.capabilities),
                         {"dev", "lint", "series", "check", "review", "publish"})
        review = self.project("config", ".", "--require", "review")
        self.assertEqual(Path(review["guide"]), POLICY / "review.md")
        self.assertEqual(Path(review["coordinator_guide"]), POLICY / "review-coordinator.md")
        self.assertEqual(review["review_language"], "en")
        self.assertEqual(review["forge"], "github")
        self.assertEqual(review["github_repository"], "SCST-project/scst")
        publication = self.project("config", ".", "--require", "publish")
        self.assertEqual(publication["github_repository"], review["github_repository"])

    def worker_source(self):
        archive = self.home / "worker"
        build_runner(archive, SCST)
        head = self.git("rev-parse", "HEAD", cwd=self.task)
        return subprocess.run([sys.executable, "-I", archive, "_lint_source", "scst",
                               self.base, head], cwd=self.task, env=self.env,
                              capture_output=True, text=True)

    def test_worker_checks_the_entire_range_with_its_own_conform(self):
        self.patch("bad.")
        tip = self.patch("last")
        self.git("branch", "topic", tip)
        result = self.worker_source()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["bad.", "last"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.task), tip)
        self.assertEqual(self.git("rev-parse", "topic"), tip)

    def test_select_scripts_by_interpreter_and_reject_unformatted_go_without_writing(self):
        self.tool("gofmt", 'test "$1" = -l\necho "$2"\n')
        self.tool("shellcheck", 'echo "$@" >> "$CALLS"\n')
        self.patch("go", "test.go", "package sample\n")
        self.patch("python", "scripts/example", "#!/usr/bin/env python3\nif\n")
        self.patch("shell", "scripts/check", "#!/bin/sh\nexit 1\n")
        result = self.worker_source()
        self.assertEqual(result.returncode, 1)
        self.assertIn("SyntaxError", result.stderr)
        self.assertIn("run gofmt", result.stderr)
        self.assertIn("-s sh -x -P SCRIPTDIR ./scripts/check", self.calls.read_text())
        self.assertEqual(self.git("status", "--porcelain", cwd=self.task), "")

    def test_versioned_pin_checks_the_selected_input_and_rejects_new_unused_variables(self):
        name = "scripts/ci/kernel-5.8.env"
        self.patch("reader", "scripts/ci/build-image", "#!/bin/bash\n")
        base = self.patch("old", name, "KERNEL_BUILD=old\n")
        self.patch("new", name, "KERNEL_BUILD=new\nEXTRA=1\n")
        seen = []

        def inspect(root, script, data=None):
            if script == "build-image":
                seen.append((root / "kernel.env").read_text())
                return []
            rows = [dict(code=2034, message="KERNEL_BUILD", line=1, column=1)]
            if data is None:
                rows.append(dict(code=2034, message="EXTRA", line=2, column=1))
            return rows

        with (mock.patch.object(lint, "diagnostics", side_effect=inspect),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertTrue(lint.check_file(self.task, name, base, {name}, self.home))
        self.assertEqual(seen, ["KERNEL_BUILD=new\nEXTRA=1\n"])
        self.assertIn("SC2034 EXTRA", errors.getvalue())
        self.assertNotIn("SC2034 KERNEL_BUILD", errors.getvalue())
