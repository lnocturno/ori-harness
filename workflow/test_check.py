#!/usr/bin/env python3
"""Unit tests for objective workflow checks."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import branches
import check
import git_ops
from snapshots import check_snapshot, repair_worktree

import projects


def run(repository: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), *args],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return completed.stdout.strip()


class GitRepositoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.repository = Path(self.temporary.name)
        run(self.repository, "init", "-q")
        # Exercise the Git workflow on a small bound project without app sources.
        project = projects.Project(
            "fixture", "main", "local", ("dev", "series", "lint"), ("tracked.txt",), (), (),
            lint=projects.LintPlan.parse({}),
        )
        original = projects.description
        self.enterContext(mock.patch.object(
            projects, "description",
            lambda name: project if name == "fixture" else original(name),
        ))
        run(self.repository, "config", "harness.project", "fixture")
        run(self.repository, "config", "user.email", "test@example.com")
        run(self.repository, "config", "user.name", "Test User")
        (self.repository / "tracked.txt").write_text("one\n", encoding="utf-8")
        run(self.repository, "add", "tracked.txt")
        run(self.repository, "-c", "commit.gpgsign=false", "commit", "-qm", "initial")
        self.base = run(self.repository, "rev-parse", "HEAD")
        (self.repository / "tracked.txt").write_text("two\n", encoding="utf-8")
        run(self.repository, "add", "tracked.txt")
        run(self.repository, "-c", "commit.gpgsign=false", "commit", "-qm", "second")
        self.head = run(self.repository, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_cli(self, *args: str) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            returncode = check.main(list(args))
        return returncode, json.loads(output.getvalue())

    def test_unbound_delivery_keeps_worktree_and_target_unchanged(self):
        run(self.repository, "config", "--unset", "harness.project")
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / "task"
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            run(self.repository, "branch", "feature", self.head)
            for command, options in (("deliver", []),
                                     ("deliver-rewrite", ["--original", self.head])):
                code, reply = self.run_cli(
                    command, "--repository", str(self.repository), "--worktree", str(task),
                    "--base", self.base, "--head", self.head, "--branch", "feature", *options
                )
                self.assertEqual(code, 2, reply)
                self.assertIn("harness.project", reply["errors"][0])
                self.assertTrue(task.exists())
                self.assertEqual(run(self.repository, "rev-parse", "feature"), self.head)

    def test_deliver_a_validated_worktree(self):
        for kind in ("new", "unchecked", "checked"):
            with self.subTest(kind=kind):
                task = self.repository / ("../" + self.repository.name + "-" + kind)
                target = self.repository / ("../" + self.repository.name + "-target")
                self.addCleanup(shutil.rmtree, task, ignore_errors=True)
                self.addCleanup(shutil.rmtree, target, ignore_errors=True)
                run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
                args = [
                    "deliver",
                    "--repository",
                    str(self.repository),
                    "--worktree",
                    str(task),
                    "--branch",
                    kind,
                    "--base",
                    self.base,
                    "--head",
                    self.head,
                ]
                if kind != "new":
                    run(self.repository, "branch", kind, self.base)
                    args.extend(["--previous", self.base])
                if kind == "checked":
                    run(self.repository, "worktree", "add", "-q", str(target), kind)
                    (target / "tracked.txt").write_text("user edits")
                    self.assertNotEqual(self.run_cli(*args)[0], 0)
                    self.assertEqual((target / "tracked.txt").read_text(), "user edits")
                    run(target, "restore", "tracked.txt")
                    self.assertNotEqual(self.run_cli(*args)[0], 0)
                    self.assertEqual(run(target, "rev-parse", "HEAD"), self.base)
                    run(target, "switch", "--detach", "-q")
                (task / "untracked").touch()
                self.assertNotEqual(self.run_cli(*args)[0], 0)
                (task / "untracked").unlink()
                self.assertEqual(self.run_cli(*args)[0], 0)
                self.assertFalse(task.exists())
                self.assertEqual(run(self.repository, "rev-parse", kind), self.head)
                if kind == "checked":
                    self.assertEqual(run(target, "status", "--porcelain"), "")

    def test_cleanup_excludes_inspection_across_worktrees(self):
        with tempfile.TemporaryDirectory() as temp:
            caller, task = (Path(temp) / name for name in ("caller", "task"))
            for path in (caller, task):
                run(self.repository, "worktree", "add", "-q", "--detach", str(path), self.head)
            run(self.repository, "branch", "result", self.head)
            git = git_ops.git
            observed = []

            def inspect(path, *args, **kwargs):
                if path == caller and args == ("rev-parse", "--absolute-git-dir"):
                    observed.append("inspect")
                    with branches.worktree_guard(caller, fcntl.LOCK_SH | fcntl.LOCK_NB):
                        pass
                    with self.assertRaises(BlockingIOError), branches.worktree_guard(
                            caller, fcntl.LOCK_EX | fcntl.LOCK_NB):
                        pass
                if args[:2] == ("worktree", "remove"):
                    observed.append("remove")
                    with self.assertRaises(BlockingIOError), branches.worktree_guard(
                            self.repository, fcntl.LOCK_SH | fcntl.LOCK_NB):
                        pass
                return git(path, *args, **kwargs)

            with mock.patch.object(branches, "git", side_effect=inspect):
                branches.require_free_target(self.repository, task, "result")
                branches.remove_delivered(caller, task, "result", self.head, [])
            self.assertEqual(observed, ["inspect", "remove"])

    def test_delivery_preserves_ignored_files_before_and_after_history_check(self):
        (self.repository / ".git/info/exclude").write_text("*.private\n")
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / "task"
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            private = task / "notes.private"
            args = ("deliver", "--repository", str(self.repository), "--worktree", str(task),
                    "--base", self.base, "--head", self.head, "--branch", "result")
            for when in ("before", "during"):
                with self.subTest(when=when), mock.patch.object(
                        branches, "require_patch_history") as lint:
                    if when == "before":
                        private.write_text("keep")
                    else:
                        lint.side_effect = lambda *_: private.write_text("keep")
                    code, result = self.run_cli(*args)
                    self.assertNotEqual(code, 0)
                    self.assertIn(private.name, result["errors"][0])
                    self.assertEqual(private.read_text(), "keep")
                    self.assertFalse(run(self.repository, "branch", "--list", "result"))
                    lint.assert_called_once()
                    private.unlink()

    def test_deliver_with_initialized_submodule(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = Path(tmp) / "child"
            task = Path(tmp) / "task"
            run(self.repository, "clone", "-q", str(self.repository), str(child))
            run(self.repository, "-c", "protocol.file.allow=always", "submodule", "add",
                "-q", str(child), "app/lib")
            run(self.repository, "commit", "-qm", "add Library")
            head = run(self.repository, "rev-parse", "HEAD")
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), head)
            run(task, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
            module = task / "app/lib"
            args = ("deliver", "--repository", str(self.repository), "--worktree", str(task),
                    "--base", self.base, "--head", head, "--branch", "result")
            run(module, "update-index", "--assume-unchanged", "tracked.txt")
            (module / "tracked.txt").write_text("hidden change")
            code, result = self.run_cli(*args)
            self.assertEqual(code, 1)
            self.assertIn("assume-unchanged", result["errors"][0])
            self.assertEqual((module / "tracked.txt").read_text(), "hidden change")
            self.assertFalse(run(self.repository, "branch", "--list", "result"))
            run(module, "update-index", "--no-assume-unchanged", "tracked.txt")
            run(module, "restore", "tracked.txt")
            for name in ("local", "ignored.cache", "tracked.txt"):
                exclude = Path(run(module, "rev-parse", "--absolute-git-dir")) / "info/exclude"
                exclude.write_text("*.cache\n")
                (module / name).write_text("keep this")
                self.assertNotEqual(self.run_cli(*args)[0], 0)
                self.assertEqual((module / name).read_text(), "keep this")
                self.assertFalse(git_ops.git_predicate(self.repository, "show-ref", "--quiet",
                                                     "--verify", "refs/heads/result"))
                if name == "tracked.txt":
                    run(module, "restore", name)
                else:
                    (module / name).unlink()
            run(module, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "--allow-empty", "-qm", "local commit")
            run(module, "checkout", "-q", "--detach", "HEAD^")
            self.assertNotEqual(self.run_cli(*args)[0], 0)
            self.assertTrue(task.exists())
            run(module, "reflog", "expire", "--expire=now", "--all")
            self.assertEqual(self.run_cli(*args)[0], 0)
            self.assertFalse(task.exists())
            self.assertEqual(run(self.repository, "rev-parse", "result"), head)

    @mock.patch.object(branches, "require_patch_history")
    def test_delivery_rechecks_occupancy_after_history_check(self, lint):
        with tempfile.TemporaryDirectory() as tmp:
            target, task = Path(tmp) / "target", Path(tmp) / "task"
            run(self.repository, "branch", "result", self.base)
            run(self.repository, "worktree", "add", "--detach", "-q", str(task), self.head)
            lint.side_effect = lambda *args: run(
                self.repository, "worktree", "add", "-q", str(target), "result"
            )
            with self.assertRaisesRegex(git_ops.CheckError, "checked out"):
                branches.deliver(self.repository, task, "result", self.base, self.head, self.base)
            self.assertEqual(run(target, "rev-parse", "HEAD"), self.base)
            self.assertEqual(run(task, "rev-parse", "HEAD"), self.head)

    def test_dirty_repair_requires_a_clean_patch_history(self):
        from ori_check.packs import write_packs
        from ori_check.snapshot import select_source

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.repository / "private.log").write_text("local diagnostics")
        (self.repository / "tracked.txt").write_text("work in progress")
        source = select_source(self.repository, None, tmp / "capture")
        write_packs(source, tmp / "repair-packs")
        (tmp / "input.json").write_text(json.dumps(dict(
            head=source.head, snapshot=source.commit,
            tree=run(source.repo, "rev-parse", "HEAD^{tree}"))))
        diagnostic = tmp / "diagnostic"
        restored = repair_worktree(self.repository, tmp, diagnostic)
        (diagnostic / "tracked.txt").write_text("fixed")
        run(diagnostic, "commit", "-qam", "Fix the issue")
        tip = run(diagnostic, "rev-parse", "HEAD")
        for base in (restored["base"], restored["head"]):
            with self.assertRaisesRegex(git_ops.CheckError, "temporary validation snapshot"):
                branches.deliver(self.repository, diagnostic, "fixed", base, tip, None)
        run(self.repository, "branch", "diagnostic", tip)
        with self.assertRaisesRegex(git_ops.CheckError, "temporary validation snapshot"):
            branches.deliver_rewrite(self.repository, diagnostic, "diagnostic", self.head, tip, tip)
        self.assertFalse(run(self.repository, "branch", "--list", "fixed"))
        self.assertTrue((diagnostic / "private.log").is_file())
        task = tmp / "patch"
        run(self.repository, "worktree", "add", "--detach", "-q", str(task), restored["base"])
        shutil.copyfile(diagnostic / "tracked.txt", task / "tracked.txt")
        run(task, "commit", "-qam", "Fix the issue")
        clean = run(task, "rev-parse", "HEAD")
        branches.deliver(self.repository, task, "fixed", restored["base"], clean, None)
        changed = run(self.repository, "diff", "--name-only", self.head, "fixed")
        self.assertEqual(changed, "tracked.txt")
        self.assertEqual((self.repository / "private.log").read_text(), "local diagnostics")
        self.assertEqual((self.repository / "tracked.txt").read_text(), "work in progress")

    def test_intermediate_gitlink_cannot_carry_a_temporary_snapshot(self):
        from ori_check.snapshot import select_source

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = "app/lib"
        run(self.repository, "-c", "protocol.file.allow=always", "submodule", "add",
            "-q", "--name", "nested", str(self.repository), path)
        run(self.repository, "commit", "-qm", "add Library")
        base = run(self.repository, "rev-parse", "HEAD")
        (self.repository / path / "tracked.txt").write_text("private work")
        source = select_source(self.repository, None, tmp / "capture")
        task = tmp / "patch"
        run(self.repository, "worktree", "add", "-q", "--detach", str(task), base)
        module = task / path
        module.rmdir()
        shutil.move(source.repo / path, module)
        snapshot = run(module, "rev-parse", "HEAD")
        run(module, "-c", "user.name=Test", "-c", "user.email=t@example.org",
            "commit", "--allow-empty", "-qm", "Fix on top of local edits")
        run(task, "add", path)
        run(task, "commit", "-qm", "Update the module")
        run(module, "checkout", "-q", "--detach", "HEAD~2")
        run(task, "add", path)
        run(task, "commit", "-qm", "Restore the original module")
        tip = run(task, "rev-parse", "HEAD")
        with self.assertRaisesRegex(git_ops.CheckError, f"snapshot {snapshot} in {path}"):
            branches.deliver(self.repository, task, "fixed", base, tip, None)
        with self.assertRaisesRegex(git_ops.CheckError, f"snapshot {snapshot} in {path}"):
            branches.deliver_rewrite(self.repository, task, "fixed", base, tip, tip)
        self.assertTrue(task.exists())
        self.assertFalse(run(self.repository, "branch", "--list", "fixed"))

    def test_delivered_repair_keeps_the_captured_submodule_after_gc(self):
        from ori_check.packs import unpack, write_packs
        from ori_check.snapshot import select_source

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            module = tmp / "upstream"
            run(self.repository, "clone", "-q", str(self.repository), str(module))
            run(self.repository, "-c", "protocol.file.allow=always", "submodule", "add",
                "--name", "lib", str(module), "app/lib")
            run(self.repository, "commit", "-qm", "add submodule")
            base = run(self.repository, "rev-parse", "HEAD")
            child = self.repository / "app/lib"
            original_child = run(child, "rev-parse", "HEAD")
            (child / "tracked.txt").write_text("captured edit")
            run(child, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "-qam", "Fix the module")
            source = select_source(self.repository, None, tmp / "capture")
            report = tmp / "report"
            report.mkdir()
            write_packs(source, report / "repair-packs")
            tree = run(source.repo, "rev-parse", "HEAD^{tree}")
            (report / "input.json").write_text(json.dumps(
                dict(head=base, snapshot=source.commit, tree=tree)))
            shutil.rmtree(source.repo)
            run(child, "reset", "--hard", original_child)
            run(child, "reflog", "expire", "--expire=now", "--all")
            run(child, "gc", "--prune=now")
            task = tmp / "task"
            repair_worktree(self.repository, report, task)
            run(task, "reset", "--mixed", base)
            run(task, "add", "app/lib")
            run(task, "commit", "-qm", "Update the module")
            tip = run(task, "rev-parse", "HEAD")
            branches.deliver(self.repository, task, "fixed", base, tip, None)
            self.assertFalse(task.exists())
            shutil.rmtree(report)
            run(child, "gc", "--prune=now")
            restored = select_source(self.repository, "fixed", tmp / "unused")
            write_packs(restored, tmp / "packs")
            unpack(tmp)
            self.assertEqual((tmp / "src/app/lib/tracked.txt").read_text(), "captured edit")
            self.assertEqual(run(tmp / "src", "rev-parse", "HEAD"), tip)
            self.assertEqual(run(child, "rev-parse", "HEAD"), original_child)

    def test_repair_keeps_relative_nested_remote_after_the_worktree_is_removed(self):
        from ori_check.packs import write_packs
        from ori_check.snapshot import select_source

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            remotes = tmp / "remotes"
            remotes.mkdir()
            inner, outer = remotes / "inner.git", remotes / "outer.git"
            run(self.repository, "clone", "--bare", ".", str(inner))
            run(self.repository, "clone", "-q", ".", str(outer))
            run(outer, "-c", "protocol.file.allow=always", "submodule", "add", str(inner), "inner")
            run(outer, "config", "-f", ".gitmodules", "submodule.inner.url", "../inner.git")
            run(outer, "add", ".gitmodules")
            run(outer, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "-qm", "add nested module")
            run(self.repository, "-c", "protocol.file.allow=always", "submodule", "add",
                str(outer), "outer")
            run(self.repository, "-c", "protocol.file.allow=always", "submodule", "update",
                "--init", "--recursive")
            run(self.repository, "commit", "-qm", "add outer module")
            receiver = tmp / "cold"
            run(self.repository, "clone", "-q", ".", str(receiver))
            run(receiver, "config", "harness.project", "fixture")
            (self.repository / "tracked.txt").write_text("repair this")
            source = select_source(self.repository, None, tmp / "capture")
            report, task = tmp / "report", tmp / "task"
            report.mkdir()
            write_packs(source, report / "repair-packs")
            (report / "input.json").write_text(json.dumps(dict(head=source.head,
                snapshot=source.commit, tree=run(source.repo, "rev-parse", "HEAD^{tree}"))))
            repair_worktree(receiver, report, task)
            run(task, "reset", "--mixed", source.head)
            run(task, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "-qam", "Apply the intended repair")
            tip = run(task, "rev-parse", "HEAD")
            branches.deliver(receiver, task, "fixed", source.head, tip, None)
            store = receiver / ".git/modules/outer/modules/inner"
            self.assertFalse(task.exists())
            self.assertEqual(run(store, "--git-dir=.", "--work-tree=.", "remote", "get-url",
                                 "origin"), str(inner))
            run(store, "--git-dir=.", "--work-tree=.", "fetch", "origin")

    def test_sparse_repair_materializes_files_outside_the_callers_cone(self):
        from ori_check.packs import write_packs
        from ori_check.snapshot import select_source

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            script = Path("scripts/check")
            (self.repository / script.parent).mkdir()
            (self.repository / script).write_text("lint entry point")
            run(self.repository, "add", "scripts")
            run(self.repository, "commit", "-qm", "add lint script")
            run(self.repository, "sparse-checkout", "set", "--cone", "app")
            (self.repository / "tracked.txt").write_text("local edits")
            source = select_source(self.repository, None, tmp / "capture")
            tree = run(source.repo, "rev-parse", "HEAD^{tree}")
            write_packs(source, tmp / "repair-packs")
            (tmp / "input.json").write_text(json.dumps(
                dict(head=source.head, snapshot=source.commit, tree=tree)))
            task = tmp / "repair"
            repair_worktree(self.repository, tmp, task)
            self.assertEqual((task / script).read_text(), "lint entry point")
            self.assertEqual((task / "tracked.txt").read_text(), "local edits")
            self.assertFalse((self.repository / script).exists())
            self.assertEqual(run(self.repository, "sparse-checkout", "list"), "app")

    def test_new_submodule_store_supports_a_normal_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp) / "upstream"
            task = Path(tmp) / "task"
            run(self.repository, "clone", "-q", str(self.repository), str(upstream))
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            run(task, "-c", "protocol.file.allow=always", "submodule", "add",
                "--name", "named-module", str(upstream), "child")
            run(task, "commit", "-qm", "add child")
            head = run(task, "rev-parse", "HEAD")
            branches.deliver(self.repository, task, "fixed", self.head, head, None)
            run(self.repository, "switch", "-q", "fixed")
            run(self.repository, "submodule", "update", "--init", "--", "child")
            child = self.repository / "child"
            self.assertEqual(run(child, "rev-parse", "HEAD"), self.head)
            self.assertEqual(run(child, "remote", "get-url", "origin"), str(upstream))

    def test_existing_branch_requires_the_entire_delivery_range(self):
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / "task"
            run(self.repository, "branch", "result", self.base)
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            run(task, "commit", "-qm", "third", "--allow-empty")
            tip = run(task, "rev-parse", "HEAD")
            with self.assertRaisesRegex(git_ops.CheckError, "base must be"):
                branches.deliver(self.repository, task, "result", self.head, tip, self.base)
            self.assertEqual(run(self.repository, "rev-parse", "result"), self.base)
            self.assertTrue(task.exists())
            run(self.repository, "branch", "wider", self.head)
            branches.deliver(self.repository, task, "wider", self.base, tip, self.head)
            self.assertEqual(run(self.repository, "rev-parse", "wider"), tip)

    def test_delivery_keeps_task_if_head_moves_during_history_check(self):
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / "task"
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            with mock.patch.object(branches, "require_patch_history",
                                   side_effect=lambda *a: run(task, "commit", "--allow-empty",
                                                              "-qm", "later change")):
                code, result = self.run_cli("deliver", "--repository", str(self.repository),
                                            "--worktree", str(task), "--branch", "result",
                                            "--base", self.base, "--head", self.head)
            self.assertEqual(code, 1)
            self.assertIn("stale snapshot", result["errors"][0])
            self.assertTrue(task.exists())
            self.assertFalse(run(self.repository, "branch", "--list", "result"))

    def test_deliver_rejects_moved_target_and_primary_checkout(self):
        task = self.repository.parent / (self.repository.name + "-task")
        self.addCleanup(shutil.rmtree, task, ignore_errors=True)
        run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
        run(self.repository, "branch", "feature", self.head)
        for checkout in (self.repository, task):
            result = self.run_cli(
                "deliver",
                "--repository",
                str(self.repository),
                "--worktree",
                str(checkout),
                "--branch",
                "feature",
                "--base",
                self.base,
                "--head",
                self.head,
                "--previous",
                self.base,
            )
            self.assertNotEqual(result[0], 0)
            self.assertTrue(checkout.is_dir())

    def test_snapshot_accepts_clean_range_and_untracked_files(self) -> None:
        (self.repository / "local.txt").write_text("local\n", encoding="utf-8")
        result = check_snapshot(self.repository, self.base, self.head)
        self.assertEqual(result["status"], "PASS")

    def test_snapshot_rejects_empty_range_by_default(self) -> None:
        result = check_snapshot(self.repository, self.head, self.head)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("empty commit range", result["errors"])

    def test_snapshot_allows_empty_initial_range_when_explicitly_requested(self) -> None:
        result = check_snapshot(
            self.repository,
            self.head,
            self.head,
            allow_empty=True,
        )
        self.assertEqual(result["status"], "PASS")

    def test_snapshot_rejects_untracked_files_when_required(self) -> None:
        (self.repository / "forgotten.txt").write_text("forgotten\n", encoding="utf-8")
        result = check_snapshot(
            self.repository,
            self.base,
            self.head,
            require_no_untracked=True,
        )
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("untracked files are present", result["errors"])

    def test_snapshot_checks_untracked_files_inside_initialized_modules(self):
        run(self.repository, "-c", "protocol.file.allow=always", "submodule", "add",
            str(self.repository), "app/lib")
        run(self.repository, "commit", "-qm", "Add Library")
        head = run(self.repository, "rev-parse", "HEAD")
        child = self.repository / "app/lib"
        run(child, "config", "status.showUntrackedFiles", "no")
        (child / "local.h").touch()
        self.assertEqual(check_snapshot(self.repository, self.head, head)["status"], "PASS")
        result = check_snapshot(self.repository, self.head, head, require_no_untracked=True)
        self.assertIn("untracked files are present", result["errors"])

    def test_snapshot_rejects_tracked_changes(self) -> None:
        (self.repository / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        result = check_snapshot(self.repository, self.base, self.head)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("unstaged tracked changes are present", result["errors"])

    def test_snapshot_rejects_non_ancestor_base(self) -> None:
        result = check_snapshot(self.repository, self.head, self.base)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("base is not an ancestor of head", result["errors"])

    def test_snapshot_accepts_rewritten_commits_with_the_same_tree(self) -> None:
        run(self.repository, "-c", "commit.gpgsign=false", "commit", "--amend", "-qm", "rewritten")
        rewritten = run(self.repository, "rev-parse", "HEAD")
        self.assertNotEqual(rewritten, self.head)
        returncode, result = self.run_cli(
            "snapshot", "--repository", str(self.repository),
            "--base", self.base, "--head", rewritten, "--same-tree-as", self.head,
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["same_tree_as"], self.head)
        self.assertEqual(result["head_tree"], result["reference_tree"])

    def test_snapshot_rejects_changes_to_the_preserved_tree(self) -> None:
        for change in ("contents", "filename", "executable mode", "symlink"):
            with self.subTest(change=change):
                run(self.repository, "reset", "--hard", self.head)
                tracked = self.repository / "tracked.txt"
                if change == "contents":
                    tracked.write_text("two \n", encoding="utf-8")
                elif change == "filename":
                    tracked.rename(self.repository / "renamed.txt")
                elif change == "executable mode":
                    tracked.chmod(0o755)
                else:
                    tracked.unlink()
                    tracked.symlink_to("two\n")
                run(self.repository, "add", "-A")
                run(self.repository, "-c", "commit.gpgsign=false", "commit", "-qm", "changed")
                changed = run(self.repository, "rev-parse", "HEAD")
                returncode, result = self.run_cli(
                    "snapshot", "--repository", str(self.repository),
                    "--base", self.base, "--head", changed, "--same-tree-as", self.head,
                )
                self.assertEqual(returncode, 1)
                self.assertIn("head tree differs from the preserved snapshot", result["errors"])
                self.assertNotEqual(result["head_tree"], result["reference_tree"])

    def test_snapshot_rejects_changed_submodule_commit(self) -> None:
        run(self.repository, "update-index", "--add", "--cacheinfo", f"160000,{self.base},module")
        run(self.repository, "-c", "commit.gpgsign=false", "commit", "-qm", "submodule")
        original = run(self.repository, "rev-parse", "HEAD")
        run(self.repository, "update-index", "--cacheinfo", f"160000,{self.head},module")
        run(self.repository, "-c", "commit.gpgsign=false", "commit", "-qm", "retarget submodule")
        candidate = run(self.repository, "rev-parse", "HEAD")
        result = check_snapshot(
            self.repository, self.base, candidate, same_tree_as=original,
        )
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("head tree differs from the preserved snapshot", result["errors"])

    def test_snapshot_classifies_invalid_tree_reference(self) -> None:
        blob = run(self.repository, "rev-parse", f"{self.head}:tracked.txt")
        for reference, expected in (("HEAD", 1), (blob, 1), ("0" * 40, 2)):
            with self.subTest(reference=reference):
                returncode, result = self.run_cli(
                    "snapshot", "--repository", str(self.repository),
                    "--base", self.base, "--head", self.head, "--same-tree-as", reference,
                )
                self.assertEqual(returncode, expected)
                self.assertEqual(result["status"], "FAIL" if expected == 1 else "BLOCKED")

    def test_reorganize_preserves_checked_out_target_wip_and_recovery(self) -> None:
        target = run(self.repository, "symbolic-ref", "HEAD")
        branches = run(self.repository, "for-each-ref", "--format=%(refname)", "refs/heads/")
        tracked = self.repository / "tracked.txt"
        tracked.write_text("staged change\n", encoding="utf-8")
        run(self.repository, "add", "tracked.txt")
        tracked.write_text("unstaged change\n", encoding="utf-8")
        local = self.repository / "untracked.txt"
        local.write_text("keep\n", encoding="utf-8")
        index_before = (self.repository / ".git" / "index").read_bytes()

        with tempfile.TemporaryDirectory(prefix="task-reorganize-") as temporary:
            worktree = Path(temporary) / "app"
            run(self.repository, "worktree", "add", "-q", "--detach", str(worktree), self.head)
            tree = run(worktree, "rev-parse", "HEAD^{tree}")
            candidate = run(worktree, "commit-tree", tree, "-p", self.base, "-m", "reorganized")
            run(worktree, "reset", "--hard", candidate)
            code, result = self.run_cli(
                "deliver-rewrite", "--repository", str(self.repository),
                "--worktree", str(worktree),
                "--branch", target.removeprefix("refs/heads/"), "--base", self.base,
                "--head", candidate, "--original", self.head,
            )
            self.assertEqual(code, 0, result)
            self.assertEqual((result["tree"], result["before"], result["after"]), (tree, 1, 1))
            self.assertEqual(result["subjects"], ["reorganized"])
            self.assertFalse(worktree.exists())
            self.assertEqual(run(self.repository, "rev-parse", target), candidate)
            self.assertEqual(run(self.repository, "rev-parse", f"{target}@{{1}}"), self.head)
            self.assertEqual(run(self.repository, "symbolic-ref", "HEAD"), target)
            self.assertEqual((self.repository / ".git" / "index").read_bytes(), index_before)
            self.assertEqual(tracked.read_text(), "unstaged change\n")
            self.assertEqual(local.read_text(), "keep\n")

            stale_update = git_ops.git(
                self.repository, "update-ref", "--no-deref", target, self.head, self.head,
                check=False,
            )
            self.assertNotEqual(stale_update.returncode, 0)
            self.assertEqual(run(self.repository, "rev-parse", target), candidate)

        self.assertEqual(
            run(self.repository, "for-each-ref", "--format=%(refname)", "refs/heads/"), branches,
        )
        run(self.repository, "update-ref", target, self.head, candidate)
        self.assertEqual(run(self.repository, "rev-parse", "HEAD"), self.head)
        self.assertEqual((self.repository / ".git" / "index").read_bytes(), index_before)
        self.assertEqual(tracked.read_text(), "unstaged change\n")
        self.assertEqual(local.read_text(), "keep\n")

    def test_deliver_rewrite_keeps_candidate_on_rebase_or_stale_target(self):
        branch = run(self.repository, "symbolic-ref", "--short", "HEAD")
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / "task"
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            candidate = run(task, "commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "prepared")
            run(task, "reset", "--hard", candidate)
            args = ("deliver-rewrite", "--repository", str(self.repository),
                    "--worktree", str(task),
                    "--base", self.base, "--original", self.head, "--head", candidate,
                    "--branch", branch)
            run(self.repository, "-c", "sequence.editor=sed -i '1s/^pick/edit/'",
                "rebase", "-i", self.base)
            code, result = self.run_cli(*args)
            self.assertNotEqual(code, 0)
            self.assertIn("pending Git operation", result["errors"][0])
            self.assertEqual(run(self.repository, "rev-parse", branch), self.head)
            self.assertTrue(task.exists())
            run(self.repository, "rebase", "--abort")
            run(self.repository, "commit", "--allow-empty", "-qm", "concurrent change")
            moved = run(self.repository, "rev-parse", "HEAD")
            self.assertNotEqual(self.run_cli(*args)[0], 0)
            self.assertEqual(run(self.repository, "rev-parse", branch), moved)
            self.assertEqual(run(task, "rev-parse", "HEAD"), candidate)

    def test_deliver_rewrite_rejects_tree_changes_and_preserves_local_files(self):
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / "task"
            run(self.repository, "branch", "feature", self.head)
            run(self.repository, "worktree", "add", "-q", "--detach", str(task), self.head)
            args = ("deliver-rewrite", "--repository", str(self.repository),
                    "--worktree", str(task),
                    "--branch", "feature", "--base", self.base, "--original", self.head)
            (task / "tracked.txt").write_text("different result")
            run(task, "commit", "-qam", "changes tree")
            code, result = self.run_cli(*args, "--head", run(task, "rev-parse", "HEAD"))
            self.assertNotEqual(code, 0)
            self.assertIn("tree differs", result["errors"][0])
            run(task, "reset", "--hard", self.head)
            run(task, "commit", "--allow-empty", "-qm", "same tree")
            head = run(task, "rev-parse", "HEAD")
            local = task / "local-data"
            local.write_text("keep")
            self.assertNotEqual(self.run_cli(*args, "--head", head)[0], 0)
            (self.repository / ".git/info/exclude").write_text("local-data\n")
            self.assertNotEqual(self.run_cli(*args, "--head", head)[0], 0)
            self.assertEqual(local.read_text(), "keep")
            self.assertEqual(run(self.repository, "rev-parse", "feature"), self.head)
            local.unlink()
            self.assertEqual(self.run_cli(*args, "--head", head)[0], 0)
            self.assertEqual(run(self.repository, "rev-parse", "feature"), head)
            self.assertFalse(task.exists())

    def test_snapshot_blocks_on_git_predicate_errors(self) -> None:
        real_git = git_ops.git

        for failing_prefix in (
            ("merge-base", "--is-ancestor"),
            ("diff", "--quiet"),
        ):
            with self.subTest(command=failing_prefix):

                def failing_git(
                    repository: Path,
                    *args: str,
                    check: bool = True,
                ) -> subprocess.CompletedProcess[str]:
                    if args[: len(failing_prefix)] == failing_prefix:
                        return subprocess.CompletedProcess(
                            ["git", *args],
                            128,
                            stdout="",
                            stderr="simulated git failure",
                        )
                    return real_git(repository, *args, check=check)

                with mock.patch.object(git_ops, "git", side_effect=failing_git):
                    result = check.run_check(
                        check.parse_args(
                            [
                                "snapshot",
                                "--repository",
                                str(self.repository),
                                "--base",
                                self.base,
                                "--head",
                                self.head,
                            ]
                        )
                    )

                self.assertEqual(result["status"], "BLOCKED")
                self.assertIn("simulated git failure", result["errors"][0])

    def test_snapshot_blocks_when_commit_is_unavailable(self) -> None:
        returncode, result = self.run_cli(
            "snapshot",
            "--repository",
            str(self.repository),
            "--base",
            "0" * 40,
            "--head",
            self.head,
        )
        self.assertEqual(returncode, 2)
        self.assertEqual(result["status"], "BLOCKED")

    def test_snapshot_rejects_invalid_commit_input(self) -> None:
        result = check.run_check(
            check.parse_args(
                [
                    "snapshot",
                    "--repository",
                    str(self.repository),
                    "--base",
                    "HEAD",
                    "--head",
                    self.head,
                ]
            )
        )
        self.assertEqual(result["status"], "FAIL")

    def test_snapshot_rejects_existing_non_commit_object(self) -> None:
        blob = run(
            self.repository,
            "hash-object",
            "-w",
            "tracked.txt",
        )
        returncode, result = self.run_cli(
            "snapshot",
            "--repository",
            str(self.repository),
            "--base",
            blob,
            "--head",
            self.head,
        )
        self.assertEqual(returncode, 1)
        self.assertEqual(result["status"], "FAIL")

    def test_cli_reports_invalid_arguments_as_failure(self) -> None:
        returncode, result = self.run_cli(
            "snapshot",
            "--repository",
            str(self.repository),
            "--base",
            self.base,
        )
        self.assertEqual(returncode, 1)
        self.assertEqual(result["status"], "FAIL")

    def test_result_branch_uses_recorded_base_without_touching_checkout(self) -> None:
        workflow_file = self.repository / "new-workflow-helper.py"
        workflow_file.write_text("new workflow\n", encoding="utf-8")
        run(self.repository, "add", workflow_file.name)
        run(self.repository, "-c", "commit.gpgsign=false", "commit", "-qm", "workflow")
        workflow_tip = run(self.repository, "rev-parse", "HEAD")
        recorded_ref = run(self.repository, "symbolic-ref", "HEAD")

        run(self.repository, "branch", "old-checkout", self.head)
        run(self.repository, "switch", "-q", "old-checkout")
        (self.repository / "tracked.txt").write_text("user change\n", encoding="utf-8")
        (self.repository / "untracked.txt").write_text("keep\n", encoding="utf-8")
        self.assertFalse(workflow_file.exists())
        self.assertEqual(
            run(self.repository, "symbolic-ref", "HEAD"),
            "refs/heads/old-checkout",
        )
        self.assertNotEqual(run(self.repository, "symbolic-ref", "HEAD"), recorded_ref)

        tree = run(self.repository, "rev-parse", f"{workflow_tip}^{{tree}}")
        later_tip = run(
            self.repository,
            "commit-tree",
            tree,
            "-p",
            workflow_tip,
            "-m",
            "later target update",
        )
        run(self.repository, "update-ref", recorded_ref, later_tip, workflow_tip)

        resolved = run(self.repository, "rev-parse", "--verify", f"{recorded_ref}^{{commit}}")
        self.assertEqual(resolved, later_tip)
        run(self.repository, "config", "--local", "harness.branchPrefix", "test-user")
        prefix = run(
            self.repository,
            "config",
            "--local",
            "--get-all",
            "harness.branchPrefix",
        )
        result_branch = f"{prefix}/result_branch"
        run(self.repository, "check-ref-format", f"refs/heads/{result_branch}")

        with tempfile.TemporaryDirectory(prefix="task-result-") as temporary:
            worktree = Path(temporary) / "app"
            run(
                self.repository,
                "worktree",
                "add",
                "-q",
                "-b",
                result_branch,
                str(worktree),
                resolved,
            )
            self.assertEqual(
                run(worktree, "symbolic-ref", "HEAD"),
                f"refs/heads/{result_branch}",
            )
            self.assertEqual(run(worktree, "rev-parse", "HEAD"), later_tip)
            run(self.repository, "worktree", "remove", str(worktree))

        self.assertEqual(
            run(self.repository, "symbolic-ref", "HEAD"),
            "refs/heads/old-checkout",
        )
        self.assertEqual(run(self.repository, "rev-parse", "HEAD"), self.head)
        self.assertEqual((self.repository / "tracked.txt").read_text(), "user change\n")
        self.assertEqual((self.repository / "untracked.txt").read_text(), "keep\n")

    def test_detached_checkout_has_no_symbolic_branch_default(self) -> None:
        run(self.repository, "switch", "-q", "--detach", self.head)
        symbolic = subprocess.run(
            ["git", "-C", str(self.repository), "symbolic-ref", "--quiet", "HEAD"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertNotEqual(symbolic.returncode, 0)
        self.assertEqual(symbolic.stdout, "")


if __name__ == "__main__":
    unittest.main()
