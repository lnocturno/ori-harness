"""Register ori project commands."""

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
    from .readiness import inspect_projects

    return inspect_projects(args)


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
    inspect.set_defaults(view="ori.project.table.doctor", view_errors=True)
    inspect.add_argument("name", nargs="?", help="registered project name or . for this worktree")
    inspect.add_argument("--extended", action="store_true",
                         help="show checkout revisions, local paths and tools")
