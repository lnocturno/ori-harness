#!/usr/bin/env python3
"""Git delivery and validation commands for the ORI patch workflow."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from git_ops import CheckBlocked, CheckError, git

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from branches import deliver, deliver_rewrite, merge_series  # noqa: E402
from ori_check.cli import checks  # noqa: E402
from reports import check_report  # noqa: E402
from snapshots import check_snapshot, repair_worktree  # noqa: E402

import projects  # noqa: E402


class CheckArgumentParser(argparse.ArgumentParser):
    """Argument parser that keeps failures in the machine-readable result path."""

    def error(self, message: str) -> None:
        raise CheckError(message)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = CheckArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    project = subparsers.add_parser("project", help="describe the bound project in this worktree")
    project.add_argument("--repository", type=Path, default=Path.cwd())
    project.add_argument("--require", help="require a supported project capability")

    bind = subparsers.add_parser("bind", help="configure a clone without installing user files")
    bind.add_argument("project", type=projects.project_argument,
                      help="bundled name or path to a project directory")
    bind.add_argument("repository", type=Path, nargs="?", default=Path.cwd())
    projects.add_binding_options(bind)

    unbind = subparsers.add_parser("unbind", help="remove a clone binding and local registration")
    unbind.add_argument("project", help="registered project name")
    unbind.add_argument("repository", type=Path, nargs="?", help="default: registered checkout")

    setup = subparsers.add_parser("check-setup", help="check the installation and bound project")
    setup.add_argument("--repository", type=Path)
    setup.add_argument("--all", action="store_true", help="inspect registered checkouts locally")
    setup.add_argument("--bin-dir", type=Path, help="override the installed command directory")

    snapshot = subparsers.add_parser("snapshot")
    snapshot.add_argument("--repository", required=True, type=Path)
    snapshot.add_argument("--base", required=True)
    snapshot.add_argument("--head", required=True)
    snapshot.add_argument("--allow-empty", action="store_true")
    snapshot.add_argument("--require-no-untracked", action="store_true")
    snapshot.add_argument("--require-full-checkout", action="store_true")
    snapshot.add_argument("--same-tree-as", help="require the tree of this literal full commit SHA")

    delivery = subparsers.add_parser("deliver", help="deliver a detached patch worktree")
    series = subparsers.add_parser("deliver-rewrite", help="deliver a same-tree series rewrite")
    merge = subparsers.add_parser("merge", help="integrate a local series and delete its branch")
    for command in (delivery, series, merge):
        command.add_argument("--repository", type=Path, default=Path.cwd())
        command.add_argument("--worktree", type=Path, required=True)
        command.add_argument("--branch", required=True)
        command.add_argument("--base", required=True)
        command.add_argument("--head", required=True)
    delivery.add_argument("--previous", help="expected tip of an existing local branch")
    series.add_argument("--original", required=True, help="original tip and tree to preserve")
    merge.add_argument("--squash", type=Path, metavar="MESSAGE_FILE",
                       help="make one commit with the message in this file")

    report = subparsers.add_parser("report", help="verify or locate a passing validation report")
    report.add_argument("folder", nargs="?", type=Path, help="default: latest matching run")
    report.add_argument("--require", default="check", choices=["check", "osak"])
    report.add_argument("--only", type=checks, help="verify this exact OSA-K analyzer selection")
    report.add_argument("--profile", help="require a report from this host profile")
    report.add_argument("--base", help="expected series base SHA")
    report.add_argument("--target", action="append", help="require the specified set of hosts")
    report.add_argument("--repository", type=Path, default=Path.cwd())
    report.add_argument("--head", required=True, help="expected full commit SHA")
    report.add_argument("--branch", help="also verify this local branch still points at the commit")

    repair = subparsers.add_parser("repair-worktree", help="restore a checked dirty snapshot")
    repair.add_argument("folder", type=Path, help="failed validation report directory")
    repair.add_argument("--repository", type=Path, default=Path.cwd())
    repair.add_argument("--worktree", required=True, type=Path, help="new detached worktree path")

    return parser.parse_args(argv)


def project_command(repository, args):
    try:
        capability = getattr(args, "require", None)
        project = projects.select(repository, getattr(args, "project", None), capability=capability)
        if args.command == "bind":
            projects.validate_options(args, project)
            projects.bind(repository, project, args)
        return dict(status="PASS", **projects.info(repository, project, capability))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(str(exc)) from exc


def run_check(args: argparse.Namespace) -> dict[str, Any]:
    try:
        if args.command == "unbind":
            from project_registry import unbind

            try:
                return unbind(args.project, args.repository)
            except (ValueError, subprocess.CalledProcessError) as exc:
                raise CheckBlocked(str(exc)) from exc
        if args.command == "check-setup":
            from readiness import diagnose, inventory

            command = Path(sys.argv[0]).absolute()
            default = command.parent if command.is_symlink() else Path.home() / ".local/bin"
            bindir = (args.bin_dir or default).expanduser().absolute()
            if args.all:
                if args.repository:
                    raise CheckError("--all cannot be combined with --repository")
                return inventory(bindir)
            args.repository = args.repository or Path.cwd()
        repository = Path(
            git(args.repository, "rev-parse", "--show-toplevel").stdout.strip()
        ).resolve()
        if args.command == "check-setup":
            return diagnose(repository, projects.select(repository), bindir)
        if args.command in ("project", "bind"):
            return project_command(repository, args)
        if args.command == "deliver":
            return deliver(
                repository, args.worktree, args.branch, args.base, args.head, args.previous
            )
        if args.command == "deliver-rewrite":
            return deliver_rewrite(repository, args.worktree, args.branch, args.base,
                                   args.head, args.original)
        if args.command == "merge":
            return merge_series(repository, args.worktree, args.branch, args.base,
                                args.head, args.squash)
        if args.command == "repair-worktree":
            return repair_worktree(repository, args.folder.resolve(), args.worktree.absolute())
        if args.command == "report":
            return check_report(
                repository, args.folder, args.head, args.branch, args.require, args.profile,
                args.target, base=args.base, only=args.only,
            )
        if args.command == "snapshot":
            return check_snapshot(
                repository,
                args.base,
                args.head,
                allow_empty=args.allow_empty,
                require_no_untracked=args.require_no_untracked,
                require_full_checkout=args.require_full_checkout,
                same_tree_as=args.same_tree_as,
            )
        raise CheckError(f"unknown command: {args.command}")
    except (CheckBlocked, OSError, ValueError, subprocess.CalledProcessError) as exc:
        result = {"errors": [str(exc)], "status": "BLOCKED"}
    except CheckError as exc:
        result = {"errors": [str(exc)], "status": "FAIL"}
    return result


def run(argv: list[str]) -> dict[str, Any]:
    try:
        args = parse_args(argv)
    except CheckError as exc:
        return {"errors": [str(exc)], "status": "FAIL"}
    return run_check(args)


def main(argv: list[str]) -> int:
    result = run(argv)
    print(json.dumps(result, sort_keys=True))
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "BLOCKED": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
