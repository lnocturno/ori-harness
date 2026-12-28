"""Lint the selected tree while leaving the user's work and Git index intact."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ori.check import lint
from ori.check.bundle import build_runner
from ori.check.common import git, oid
from ori.check.snapshot import series_base
from projects import LintPlan, Project


class WorkerLint(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.home / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.org")
        (self.repo / "old.py").touch()
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.base = oid(self.repo)
        (self.repo / "old.py").rename(self.repo / "new.py")
        for name, peer in (("first", "second"), ("second", "first")):
            script = self.repo / name
            script.write_text(f"""#!/bin/sh
set -eu
test -z "${{EXAMPLE_SKIP-}}"
test "$EXAMPLE_KEEP" = keep
test ! -s new.py
test ! -e private
touch {name}.ready
for i in $(seq 100); do test ! -f {peer}.ready || break; sleep .02; done
test -f {peer}.ready
printf '%s' "$*"
""")
            script.chmod(0o755)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "topic")
        self.head = oid(self.repo)
        (self.repo / "new.py").write_text("dirty")
        (self.repo / "private").touch()
        manifest = self.home / "project.toml"
        manifest.write_text("""
[project]
name = "sample"
base_branch = "main"
forge = "local"
capabilities = ["check", "lint"]
[repository]
required_files = []
required_submodules = []
[check.commands.unit]
argv = ["python3", "test.py"]
[lint]
unset_env = ["EXAMPLE_SKIP"]
[lint.scripts]
one = "first"
[lint.diff_scripts]
two = "second"
""")
        self.project = Project.load(manifest)
        self.runner = build_runner(self.home / "worker", self.project)

    def test_pinned_wrappers_overlap_and_preserve_uncommitted_work(self):
        tree = self.home / "work-lint"
        git(self.repo, "clone", "-q", "--shared", self.repo, tree)
        directory = self.home / "lint"
        directory.mkdir()
        result = subprocess.run(
            [sys.executable, "-I", self.runner, "_lint", "sample", self.base, self.head, directory],
            cwd=tree,
            env=dict(os.environ, BUILD_JOBS="2", EXAMPLE_SKIP="skip", EXAMPLE_KEEP="keep"),
            capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        manifest = dict(base=self.base, snapshot=self.head)
        checks = lint.verified_checks(directory, 0, manifest, self.project)
        self.assertEqual([c["name"] for c in checks], ["git diff --check", "one", "two (diff)"])
        self.assertEqual((directory / "2.log").read_text(), self.base)
        self.assertEqual((self.repo / "new.py").read_text(), "dirty")
        self.assertFalse((self.repo / "first.ready").exists())
        self.assertEqual(oid(self.repo), self.head)
        with self.assertRaises(ValueError):
            lint.verified_checks(directory, 0, dict(manifest, base=self.head), self.project)
        (directory / "1.log").write_text("modified")
        with self.assertRaises(ValueError):
            lint.verified_checks(directory, 0, manifest, self.project)

    def test_infrastructure_failure_does_not_certify_lint_findings(self):
        directory = self.home / "lint"
        directory.mkdir()
        tree = self.home / "work-lint"
        git(self.repo, "clone", "-q", "--shared", self.repo, tree)
        (tree / "first").unlink()
        result = subprocess.run(
            [sys.executable, "-I", self.runner, "_lint", "sample", self.base, self.head, directory],
            cwd=tree, env=dict(os.environ, BUILD_JOBS="2"), capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        with self.assertRaisesRegex(ValueError, "invalid lint result"):
            lint.verified_checks(directory, 1, dict(base=self.base, snapshot=self.head),
                                 self.project)

    def test_range_includes_deletions_and_requires_ancestry(self):
        self.assertEqual(series_base(self.repo, self.head, self.project, self.base),
                         self.base)
        paths = lint.changed_paths(self.repo, self.base, self.head)
        self.assertCountEqual(paths, ["old.py", "new.py", "first", "second"])
        self.assertEqual(LintPlan.parse({"ruff": {}}).ruff.files(self.repo, paths), ["new.py"])

    def test_lint_profiles_cannot_enable_analyzer_or_unlisted_work(self):
        for flag in ("checkpatch", "unlisted"):
            with self.assertRaisesRegex(ValueError, "unsupported lint"):
                LintPlan.parse({flag: True})

    def test_lint_only_accepts_named_environment_variables(self):
        self.assertEqual(LintPlan.parse({}).unset_env, ())
        for invalid in ("VAR", ["NAME=value"], ["2NAME"], [None]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "unset_env"):
                LintPlan.parse({"unset_env": invalid})
