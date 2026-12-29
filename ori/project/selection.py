"""Choose one local checkout. Each workflow decides which revision to use."""

from pathlib import Path

import projects
from ori.common.git import CheckError, git

from . import registry


def arguments(parser):
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--repo", type=Path, metavar="PATH",
                        help="use this worktree (default: current directory)")
    source.add_argument("--project", metavar="NAME", help="use the registered primary checkout")
    return source


def root(path):
    top = git(path, "rev-parse", "--show-toplevel").stdout.rstrip("\n")
    return Path(top).resolve()


def checkout(args, *, cwd=None):
    if args.project is None:
        return root((cwd or Path.cwd()) / (args.repo or "."))
    if args.project == ".":
        raise CheckError("omit --project to use the current worktree")
    entry = registry.load().projects.get(args.project)
    if entry is None:
        raise CheckError(f"unregistered project: {args.project}")
    path = entry.checkout()
    check_binding(path, args.project)
    return path


def check_binding(path, name):
    # Standalone audit registrations have no adapter. Never borrow another binding.
    bound = projects.binding(path)
    if bound is not None and bound != name:
        raise CheckError(f"{path} is bound to {bound}, expected {name}")
