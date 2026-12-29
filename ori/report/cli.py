"""Register ori report commands."""

from pathlib import Path

from ori.check.preview import revision
from ori.common.cli import command
from ori.common.git import resolve_revision
from ori.osak.cli import checks
from ori.project.selection import arguments, checkout

from .verify import check_report


def verify(args):
    repo = checkout(args)
    head = resolve_revision(repo, args.ref)
    base = resolve_revision(repo, args.base) if args.base is not None else None
    if not args.json:
        print(f"Source  {revision(args.ref, head)}  ·  local changes excluded")
    return check_report(repo, args.folder, head, args.branch, args.require,
                        host=args.host, base=base, only=args.only)


def add_commands(group):
    actions = group.add_subparsers(required=True)
    report = command(actions, "verify", "Verify worker evidence for a committed revision", verify)
    arguments(report)
    report.add_argument("--ref", metavar="REV", default="HEAD",
                        help="local commit (default: HEAD, local changes excluded)")
    report.add_argument("--base", metavar="REV", help="expected series base revision")
    report.add_argument("folder", nargs="?", type=Path, help="default: latest matching run")
    report.add_argument("--require", default="check", choices=["check", "osak"])
    report.add_argument("--only", type=checks, help="verify this exact OSA-K analyzer selection")
    report.add_argument("--host", metavar="NAME", help="require this host name in the report")
    report.add_argument("--branch", help="also verify this local branch still points at the commit")
