"""Register ori project commands."""

import argparse
from pathlib import Path

import projects
from ori.common.cli import command, root

from . import inventory, registry, skills, status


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
    group.formatter_class = argparse.RawDescriptionHelpFormatter
    group.epilog = """Examples:
  ori project list              Find a checkout and its automation settings
  ori project show scst         Inspect one registered project
  ori project skills scst       Find relevant skills and descriptions
  ori project doctor .          Diagnose the current worktree
  ori project doctor --extended Inspect the installation and tools"""

    def usage(args):
        args.display = lambda result: group.print_help()
        return dict(status="PASS")

    group.set_defaults(handler=usage, json=False)
    actions = group.add_subparsers(dest="command")
    listing = command(actions, "list", "Find registered repositories, adapters and automation",
                      inventory.list_projects)
    listing.set_defaults(view="ori.project.table.list_projects")
    overview = command(actions, "status", "Compare local Git state without fetching",
                       status.status)
    overview.set_defaults(view="ori.project.table.status")
    info = command(actions, "show", "Describe the current worktree or a registered project",
                   inventory.show)
    info.set_defaults(view="ori.project.table.show")
    info.add_argument("name", nargs="?", help="registered project name")
    info.add_argument("--require", help="require a supported project capability")

    catalog = command(actions, "skills", "Browse shared and project skills", skills.catalog)
    catalog.set_defaults(view="ori.project.table.skills")
    catalog.add_argument("name", nargs="?", help="filter by registered project")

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
