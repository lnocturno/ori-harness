"""Register ori report commands."""

from pathlib import Path

from ori.common.cli import command
from ori.osak.cli import checks
from ori.project.selection import arguments, checkout

from .verify import check_report


def add_commands(group):
    actions = group.add_subparsers(required=True)
    report = command(actions, "verify", "Verify worker evidence for a committed revision",
                     lambda a: check_report(checkout(a), a.folder, a.head, a.branch, a.require,
                                            host=a.host, base=a.base, only=a.only))
    report.add_argument("folder", nargs="?", type=Path, help="default: latest matching run")
    report.add_argument("--require", default="check", choices=["check", "osak"])
    report.add_argument("--only", type=checks, help="verify this exact OSA-K analyzer selection")
    report.add_argument("--host", metavar="NAME", help="require this host name in the report")
    report.add_argument("--base", help="expected series base SHA")
    arguments(report)
    report.add_argument("--head", required=True, help="expected full commit SHA")
    report.add_argument("--branch", help="also verify this local branch still points at the commit")
