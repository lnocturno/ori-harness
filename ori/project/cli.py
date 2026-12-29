"""Register ori project commands."""

import argparse
from functools import partial
from pathlib import Path

import projects
from ori.common.cli import command
from ori.common.git import CheckError

from . import inventory, registry, selection, skills, sources


def bind(args):
    repo = selection.root(args.repository or Path.cwd())
    project = projects.select(repo, args.project)
    projects.validate_options(args, project)
    projects.bind(repo, project, args)
    return dict(status="PASS", **projects.info(repo, project))


def config(args):
    if args.require and args.name is None:
        raise CheckError("ori project config --require needs a project name or .")
    selected = inventory.targets(args.name)
    if args.name is None:
        return inventory.overview(selected, args.extended)
    target, = selected
    if not args.json:
        args.display = partial(args.display, current=args.name == ".")
    return dict(status="PASS", **inventory.profile(
        target, capability=args.require, extended=args.extended,
    ))


def selector(parser, detail):
    parser.add_argument("name", nargs="?", help="registered project or . for this worktree "
                        "(default: all registered projects)")
    parser.add_argument("--extended", action="store_true", help=detail)


def doctor(args):
    from .readiness import inspect_projects

    return inspect_projects(args)


def add_commands(group):
    group.formatter_class = argparse.RawDescriptionHelpFormatter
    group.epilog = """Examples:
  ori project config            Find registered checkouts and automation settings
  ori project config scst       Inspect the main checkout and its checks
  ori project config .          Inspect this worktree
  ori project skills scst       Find relevant skills and descriptions
  ori project doctor .          Diagnose the current worktree
  ori project doctor --extended Inspect the installation and tools"""

    def usage(args):
        args.display = lambda result: group.print_help()
        return dict(status="PASS")

    group.set_defaults(handler=usage, json=False)
    actions = group.add_subparsers(dest="command")
    info = command(actions, "config", "Inspect registered projects or one worktree", config)
    info.set_defaults(view="ori.project.table.config")
    selector(info, "include workflow details or one checkout's requirements")
    info.add_argument("--require", help="look up a capability for one project or .")

    catalog = command(actions, "skills", "Browse shared and project skills", skills.catalog)
    catalog.set_defaults(view="ori.project.table.skills")
    selector(catalog, "show link and source paths")

    setup = command(actions, "bind", "Register a checkout and its project", bind)
    setup.add_argument("project", type=projects.project_argument,
                       help="bundled name or path to a project directory")
    setup.add_argument("repository", type=Path, nargs="?", help="default: current directory")
    projects.add_binding_options(setup)

    register = command(actions, "register", "Register an audit source without binding an adapter",
                       lambda a: sources.register(a.name, a.path, a.ref))
    register.add_argument("name", help="registered project name")
    register.add_argument("path", type=Path, help="checkout or linked worktree")
    register.add_argument("--ref", metavar="BRANCH", help="local branch for findings and repairs")

    remove = command(actions, "unbind", "Remove a clone binding and local registration",
                     lambda a: registry.unbind(a.project, a.repository))
    remove.add_argument("project", help="registered project name")
    remove.add_argument("repository", type=Path, nargs="?", help="default: registered checkout")

    inspect = command(actions, "doctor", "Check local installation and project readiness", doctor)
    inspect.set_defaults(view="ori.project.table.doctor", view_errors=True)
    selector(inspect, "show checkout revisions, local paths and tools")
