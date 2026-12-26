import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori_check import analyzers
from ori_check.common import git, oid
from ori_check.snapshot import (
    Source,
    input_revision,
    reject_private_inputs,
    select_source,
)

from tests.check.check_fixtures import fixture as policy


def init(repo):
    subprocess.run(["git", "init", "-q", repo], check=True)
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@localhost")


class SourceSelection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "app"
        init(self.root)
        self.registry = self.root / "scripts/sample.py"
        self.registry.parent.mkdir()
        self.registry.write_text("original")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "base")
        self.base = oid(self.root)
        self.scratch = self.tmp / "scratch"

    def test_driver_blocks_private_inputs_before_snapshot_and_after_deletion(self):
        paths = policy("driver").private_paths
        fixture = self.root / "private/keys/test.key"
        fixture.parent.mkdir(parents=True)
        fixture.touch()
        for staged in (False, True):
            if staged:
                git(self.root, "add", ".")
            with self.subTest(staged=staged), self.assertRaisesRegex(ValueError, "snapshot"):
                reject_private_inputs(self.root, input_revision(self.root, None), paths)
            reject_private_inputs(self.root, input_revision(self.root, self.base), paths)
        git(self.root, "commit", "-qm", "empty fixture")
        git(self.root, "rm", "-q", "--", str(fixture))
        git(self.root, "commit", "-qm", "delete fixture")
        with self.assertRaisesRegex(ValueError, "history"):
            reject_private_inputs(self.root, input_revision(self.root, "HEAD"), paths)

    def test_clean_worktree_uses_head_directly(self):
        self.assertEqual(
            select_source(self.root, None, self.scratch), Source(self.root, self.base, self.base)
        )
        self.assertFalse(self.scratch.exists())

    def test_discovery_pins_the_config_directory_from_the_commit(self):
        (self.root / "rules").symlink_to("scripts")
        git(self.root, "add", "rules")
        git(self.root, "commit", "-qm", "link to project policies")
        selected = select_source(self.root, "HEAD", self.scratch)
        (self.root / "rules").unlink()
        with patch.object(analyzers.discovery, "validate", return_value={"inventory": True}):
            data, config = analyzers.discover("sample", selected, selected,
                                              self.tmp / "copy", config_dir="rules")
        self.assertEqual((data, config), ({"inventory": True}, "scripts"))

    def test_requested_revision_owns_inventory_even_when_branch_moves(self):
        git(self.root, "branch", "check-this")
        (self.root / "later").touch()
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "next")
        self.registry.unlink()
        (self.root / "untracked").touch()
        selected = select_source(self.root, "check-this", self.scratch)
        git(self.root, "branch", "-f", "check-this", "HEAD")
        self.assertEqual(selected, Source(self.root, self.base, self.base))
        with patch.object(analyzers.discovery, "validate") as validate:
            checkout = self.tmp / "discovery"
            analyzers.discover("sample", selected, selected, checkout, config_dir="config")
            validate.assert_called_once_with(selected.repo, checkout, "sample", config_dir="config")
            self.assertEqual((checkout / "scripts/sample.py").read_text(), "original")
            self.assertFalse((checkout / "later").exists())
            self.assertFalse((checkout / "untracked").exists())
        self.assertFalse(self.scratch.exists())

    def test_implicit_worktree_checks_untracked_files(self):
        (self.root / "new").write_text("local")
        selected = select_source(self.root, None, self.scratch)
        self.assertEqual((selected.repo, selected.head), (self.scratch, self.base))
        self.assertEqual(git(selected.repo, "show", selected.commit + ":new"), b"local")

    def test_unstaged_file_to_directory_replacement(self):
        self.registry.unlink()
        self.registry.mkdir()
        (self.registry / "entry.py").write_text("new module")
        (self.registry / "local.cache").touch()
        (self.root / ".git/info/exclude").write_text("*.cache\n")
        before = git(self.root, "ls-files", "--stage")
        selected = select_source(self.root, None, self.scratch)
        path = "scripts/sample.py"
        self.assertEqual(git(selected.repo, "ls-tree", "-r", "--name-only", "HEAD", "--", path),
                         b"scripts/sample.py/entry.py\n")
        self.assertEqual(git(selected.repo, "show", f"HEAD:{path}/entry.py"), b"new module")
        self.assertEqual(git(self.root, "ls-files", "--stage"), before)

    def test_file_replaced_by_nested_repository_still_fails(self):
        self.registry.unlink()
        init(self.registry)
        with self.assertRaisesRegex(ValueError, "untracked repository"):
            select_source(self.root, None, self.scratch)

    def test_populated_skip_worktree_file_cannot_hide_worktree_changes(self):
        git(self.root, "update-index", "--skip-worktree", "scripts/sample.py")
        self.registry.write_text("hidden local changes")
        with self.assertRaisesRegex(ValueError, "populated skip-worktree"):
            select_source(self.root, None, self.scratch)
        self.assertEqual(self.registry.read_text(), "hidden local changes")

    def test_sparse_snapshot_preserves_index_blobs_and_real_deletions(self):
        outside = self.root / "other/hidden.c"
        outside.parent.mkdir()
        outside.write_text("original")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "outside cone")
        shallow = self.tmp / "shallow"
        git(self.tmp, "clone", "-q", "--depth=1", self.root.as_uri(), shallow)
        git(shallow, "sparse-checkout", "set", "--cone", "--sparse-index", "scripts")
        self.assertFalse((shallow / "other/hidden.c").exists())
        (shallow / "scripts/sample.py").unlink()
        selected = select_source(shallow, None, self.scratch)
        changes = git(selected.repo, "diff", "--name-status", selected.head, selected.commit)
        self.assertEqual(changes, b"D\tscripts/sample.py\n")
        staged_file = self.tmp / "staged"
        staged_file.write_text("staged outside the sparse worktree")
        staged = git(shallow, "hash-object", "-w", staged_file)
        git(shallow, "update-index", "--cacheinfo", "100644", staged.strip(), "other/hidden.c")
        git(shallow, "update-index", "--skip-worktree", "other/hidden.c")
        selected = select_source(shallow, None, self.tmp / "second")
        self.assertEqual(git(selected.repo, "rev-parse", "HEAD:other/hidden.c"), staged)
        self.assertFalse((shallow / "other/hidden.c").exists())
