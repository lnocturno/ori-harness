"""Register ori snapshot commands."""

from pathlib import Path

from ori.common.cli import command, root

from . import worktree


def add_commands(group):
    actions = group.add_subparsers(required=True)
    verify = command(actions, "verify", "Check the committed range and worktree contents",
                     lambda a: worktree.check_snapshot(
                         root(a), a.base, a.head, allow_empty=a.allow_empty,
                         require_no_untracked=a.require_no_untracked,
                         require_full_checkout=a.require_full_checkout, same_tree_as=a.same_tree_as,
                     ))
    verify.add_argument("--repository", type=Path)
    verify.add_argument("--base", required=True, help="full base commit SHA")
    verify.add_argument("--head", required=True, help="expected full HEAD commit SHA")
    verify.add_argument("--allow-empty", action="store_true")
    verify.add_argument("--require-no-untracked", action="store_true")
    verify.add_argument("--require-full-checkout", action="store_true")
    verify.add_argument("--same-tree-as", help="require the tree of this full commit SHA")

    restore = command(actions, "restore", "Recover the worktree input of a failed check",
                      lambda a: worktree.repair_worktree(root(a), a.folder.resolve(),
                                                           a.worktree.absolute()))
    restore.add_argument("folder", type=Path, help="failed validation report directory")
    restore.add_argument("--repository", type=Path)
    restore.add_argument("--worktree", required=True, type=Path, help="new detached worktree path")
