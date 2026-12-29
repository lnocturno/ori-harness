"""Register ori branch commands."""

from pathlib import Path

from ori.common.cli import command
from ori.project.selection import arguments, checkout

from . import operations


def add_commands(group):
    actions = group.add_subparsers(required=True)

    def branch(name, description, handler):
        parser = command(actions, name, description, handler)
        arguments(parser)
        parser.add_argument("--worktree", type=Path, required=True, help="detached task worktree")
        parser.add_argument("--branch", required=True, help="local topic branch")
        parser.add_argument("--base", required=True, help="full base commit SHA")
        parser.add_argument("--head", required=True, help="full topic commit SHA")
        return parser

    delivery = branch("deliver", "Create or advance a local topic from a detached worktree",
                      lambda a: operations.deliver(checkout(a), a.worktree, a.branch, a.base,
                                                 a.head, a.previous))
    delivery.add_argument("--previous", help="expected tip of an existing local branch")
    series = branch("rewrite", "Replace a local series while preserving its final tree",
                    lambda a: operations.deliver_rewrite(checkout(a), a.worktree, a.branch, a.base,
                                                        a.head, a.original))
    series.add_argument("--original", required=True, help="original tip and tree to preserve")
    merge = branch("merge", "Check and integrate a local topic, then delete its branch",
                   lambda a: operations.merge_series(checkout(a), a.worktree, a.branch, a.base,
                                                    a.head, a.squash))
    merge.add_argument("--squash", type=Path, metavar="MESSAGE_FILE",
                       help="make one commit with the message in this file")
