"""Register ori project commands."""

import sys
from pathlib import Path

import install
import projects
from ori.common.cli import command, root

from . import registry


def show(args):
    repo = root(args)
    project = projects.select(repo, capability=args.require)
    return dict(status="PASS", **projects.info(repo, project, args.require))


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
    args.display = args.display_failure = print_doctor
    return result


def add_commands(group):
    actions = group.add_subparsers(dest="command", required=True)
    info = command(actions, "show", "Describe the bound project in this worktree", show)
    info.add_argument("--repository", type=Path)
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
    scope = inspect.add_mutually_exclusive_group()
    scope.add_argument("--repository", type=Path)
    scope.add_argument("--all", action="store_true", help="inspect all registered checkouts")
    inspect.add_argument("--bin-dir", type=Path, help="override the installed command directory")


def print_doctor(result):
    if "projects" in result:
        print(f"{result['status']}  {len(result['projects'])} registered projects")
        for label, revision in result["checkout"].items():
            print(f"{label}: {revision or 'unknown'}")
        for name, row in result["projects"].items():
            print(f"{row['status']:8} {name:20} {row.get('repository', '')}")
            for error in row["errors"]:
                print(f"  {error}")
        return
    print(result["status"])
    install.print_setup(result)
