"""Register ori project commands."""

import sys
from pathlib import Path

import projects
from ori.common.cli import command, root

from . import inventory, registry, status


def bind(args):
    repo = root(args)
    project = projects.select(repo, args.project)
    projects.validate_options(args, project)
    projects.bind(repo, project, args)
    return dict(status="PASS", **projects.info(repo, project))


def doctor(args):
    from ori.project.readiness import diagnose, inventory

    command = Path(sys.argv[0]).absolute()
    default = command.parent if command.is_symlink() else Path.home() / ".local/bin"
    bindir = (args.bin_dir or default).expanduser().absolute()
    if args.all:
        result = inventory(bindir)
    else:
        repo = root(args)
        result = diagnose(repo, projects.select(repo), bindir)
    if not args.json:
        args.display_failure = args.display
    return result


def add_commands(group):
    actions = group.add_subparsers(dest="command", required=True)
    overview = command(actions, "status", "Show Git state and automation across projects",
                       status.status)
    overview.set_defaults(view="ori.project.table.status")
    info = command(actions, "show", "Describe the current worktree or a registered project",
                   inventory.show)
    info.add_argument("name", nargs="?", help="registered project name")
    info.add_argument("--require", help="require a supported project capability")

    setup = command(actions, "bind", "Register a checkout and its project", bind)
    setup.add_argument("project", type=projects.project_argument,
                       help="bundled name or path to a project directory")
    setup.add_argument("repository", type=Path, nargs="?", help="default: current directory")
    projects.add_binding_options(setup)

    remove = command(actions, "unbind", "Remove a clone binding and local registration",
                     lambda a: registry.unbind(a.project, a.repository))
    remove.add_argument("project", help="registered project name")
    remove.add_argument("repository", type=Path, nargs="?", help="default: registered checkout")

    inspect = command(actions, "doctor", "Check local installation and project readiness", doctor)
    inspect.set_defaults(view="ori.project.table.display")
    scope = inspect.add_mutually_exclusive_group()
    scope.add_argument("--repository", type=Path)
    scope.add_argument("--all", action="store_true", help="inspect all registered checkouts")
    inspect.add_argument("--bin-dir", type=Path, help="override the installed command directory")
