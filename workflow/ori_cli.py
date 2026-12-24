"""Manage local projects, findings, branches, merge requests and check reports."""

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import branches
import journal_cli
import mr.cli as mr_monitor
import mr.fix as mr_fix
import mr.publish as mr_publication
import mr.status as mr_status
import mr.table as mr_table
import project_registry
import snapshots
from git_ops import CheckBlocked, CheckError, git
from mr.inventory import sync
from ori_check.cli import checks
from reports import check_report

import install
import projects


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message):
        raise CheckError(f"{self.prog}: {message}")


def root(args):
    directory = args.repository or Path.cwd()
    return Path(git(directory, "rev-parse", "--show-toplevel").stdout.rstrip("\n")).resolve()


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
    from readiness import diagnose, inventory

    command = Path(sys.argv[0]).absolute()
    default = command.parent if command.is_symlink() else Path.home() / ".local/bin"
    bindir = (args.bin_dir or default).expanduser().absolute()
    if args.all:
        return inventory(bindir)
    repo = root(args)
    return diagnose(repo, projects.select(repo), bindir)


def command(group, name, help_text, handler):
    parser = group.add_parser(name, help=help_text, description=help_text)
    parser.add_argument("--json", action="store_true", help="print a machine-readable result")
    parser.set_defaults(handler=handler)
    return parser


def project_commands(group):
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
                     lambda a: project_registry.unbind(a.project, a.repository))
    remove.add_argument("project", help="registered project name")
    remove.add_argument("repository", type=Path, nargs="?", help="default: registered checkout")

    inspect = command(actions, "doctor", "Check local installation and project readiness", doctor)
    scope = inspect.add_mutually_exclusive_group()
    scope.add_argument("--repository", type=Path)
    scope.add_argument("--all", action="store_true", help="inspect all registered checkouts")
    inspect.add_argument("--bin-dir", type=Path, help="override the installed command directory")


def branch_commands(group):
    actions = group.add_subparsers(required=True)

    def branch(name, description, handler):
        parser = command(actions, name, description, handler)
        parser.add_argument("--repository", type=Path)
        parser.add_argument("--worktree", type=Path, required=True, help="detached task worktree")
        parser.add_argument("--branch", required=True, help="local topic branch")
        parser.add_argument("--base", required=True, help="full base commit SHA")
        parser.add_argument("--head", required=True, help="full topic commit SHA")
        return parser

    delivery = branch("deliver", "Create or advance a local topic from a detached worktree",
                      lambda a: branches.deliver(root(a), a.worktree, a.branch, a.base, a.head,
                                                 a.previous))
    delivery.add_argument("--previous", help="expected tip of an existing local branch")
    series = branch("rewrite", "Replace a local series while preserving its final tree",
                    lambda a: branches.deliver_rewrite(root(a), a.worktree, a.branch, a.base,
                                                        a.head, a.original))
    series.add_argument("--original", required=True, help="original tip and tree to preserve")
    merge = branch("merge", "Check and integrate a local topic, then delete its branch",
                   lambda a: branches.merge_series(root(a), a.worktree, a.branch, a.base,
                                                    a.head, a.squash))
    merge.add_argument("--squash", type=Path, metavar="MESSAGE_FILE",
                       help="make one commit with the message in this file")


def mr_commands(group):
    actions = group.add_subparsers(dest="command", required=True)
    mr_fix.add_commands(actions, command)
    status = command(actions, "status",
                     "Show open merge requests and pull requests across projects", mr_status.status)
    status.add_argument("--mine", action="store_true", help="only requests you authored")
    status.add_argument("--project", help="only this registered project")
    status.add_argument("--refresh", action="store_true", help="refresh from the forge first")
    status.set_defaults(display=mr_table.display)
    refresh = command(actions, "sync", "Refresh the shared project inventory", sync)
    refresh.add_argument("--project", help="only this registered project")
    refresh.set_defaults(display=mr_table.display_sync)

    prepare = command(actions, "prepare", "Pin a publication plan (save with --json)",
                      mr_publication.run)
    prepare.add_argument("--source", help="default: checked-out local branch")
    prepare.add_argument("--target", help="default: bound project base branch")
    prepare.add_argument("--head", help="require this exact source SHA")

    publish = command(actions, "publish", "Push a checked branch and open or reuse its MR or PR",
                      mr_publication.run)
    publish.add_argument("--title", required=True)
    publish.add_argument("--description-file", type=Path, required=True)
    state = publish.add_mutually_exclusive_group()
    state.add_argument("--draft", dest="draft", action="store_true")
    state.add_argument("--ready", dest="draft", action="store_false")
    publish.set_defaults(draft=None)
    publish.add_argument("--report-dir", type=Path, required=True, help="passing ori-check report")
    publish.add_argument("--rewrite-from", metavar="SHA",
                         help="expected remote source SHA before authorized series rewrite")

    verify = command(actions, "verify", "Read back a publication attempt without publishing",
                     mr_publication.run)
    for parser in (publish, verify):
        parser.add_argument("--plan", type=Path, required=True, help="saved ori mr prepare --json")
    for parser in (prepare, publish, verify):
        parser.add_argument("--repository", type=Path, help="bound checkout (default: cwd)")

    monitor = actions.add_parser("monitor", help="inspect and coordinate review queues")
    mr_monitor.add_commands(monitor, command)


def snapshot_commands(group):
    actions = group.add_subparsers(required=True)
    verify = command(actions, "verify", "Check the committed range and worktree contents",
                     lambda a: snapshots.check_snapshot(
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
                      lambda a: snapshots.repair_worktree(root(a), a.folder.resolve(),
                                                           a.worktree.absolute()))
    restore.add_argument("folder", type=Path, help="failed validation report directory")
    restore.add_argument("--repository", type=Path)
    restore.add_argument("--worktree", required=True, type=Path, help="new detached worktree path")


def report_commands(group):
    actions = group.add_subparsers(required=True)
    report = command(actions, "verify", "Verify worker evidence for a committed revision",
                     lambda a: check_report(root(a), a.folder, a.head, a.branch, a.require,
                                            a.profile, a.target, base=a.base, only=a.only))
    report.add_argument("folder", nargs="?", type=Path, help="default: latest matching run")
    report.add_argument("--require", default="check", choices=["check", "osak"])
    report.add_argument("--only", type=checks, help="verify this exact OSA-K analyzer selection")
    report.add_argument("--profile", help="require a report from this host profile")
    report.add_argument("--base", help="expected series base SHA")
    report.add_argument("--target", action="append", help="require the specified set of hosts")
    report.add_argument("--repository", type=Path)
    report.add_argument("--head", required=True, help="expected full commit SHA")
    report.add_argument("--branch", help="also verify this local branch still points at the commit")


def run_journal(args):
    cwd = Path.cwd()
    for path in (cwd, *cwd.parents):
        if path.name == "work" and (path.parent / "job.json").is_file():
            from audit import commands

            args.display = lambda result: print(json.dumps(result, ensure_ascii=False))
            return dict(status="PASS", **commands.dispatch(path.parent, args))
    return dict(status="PASS", **journal_cli.dispatch(cwd, args))


def parse_args(argv):
    parser = Parser(prog="ori", description=__doc__)
    groups = parser.add_subparsers(required=True)
    project_commands(groups.add_parser("project", help="manage local project bindings"))
    branch_commands(groups.add_parser("branch", help="deliver or integrate a topic"))
    journal_cli.add_commands(groups.add_parser("journal", help="manage project findings"),
                             command, run_journal)
    mr_commands(groups.add_parser("mr", help="inspect, publish and review merge or pull requests"))
    snapshot_commands(groups.add_parser("snapshot", help="verify or recover a worktree"))
    report_commands(groups.add_parser("report", help="inspect worker evidence"))
    return parser.parse_args(argv)


def print_result(result):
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
    if "readiness" in result:
        install.print_setup(result)
        return
    for key, value in result.items():
        if key == "status" or value is None or value == []:
            continue
        label = key.replace("_", " ").capitalize()
        if key in {"subjects", "errors", "issues"}:
            print(f"{label}:")
            for line in value:
                print(f"  {line}")
            continue
        if isinstance(value, (list, tuple)):
            value = ", ".join(value)
        print(f"{label}: {value}")


def main(argv):
    display = print_result
    try:
        args = parse_args(argv)
    except CheckError as exc:
        # Even a malformed request can ask for a machine-readable diagnostic.
        result = dict(status="FAIL", errors=[str(exc)])
        machine = "--json" in argv
    else:
        machine = args.json
        result = execute(args)
        if result["status"] in ("PASS", "INCOMPLETE"):
            display = getattr(args, "display", print_result)
    if machine:
        print(json.dumps(result, sort_keys=True))
    else:
        display(result)
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "BLOCKED": 2}[result["status"]]


def execute(args):
    try:
        return args.handler(args)
    except CheckError as exc:
        return dict(status="FAIL", errors=[str(exc)])
    except (CheckBlocked, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return dict(status="BLOCKED", errors=[str(exc)])
