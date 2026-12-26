"""Register ori report commands."""

from pathlib import Path

from ori.common.cli import command, root
from ori.osak.cli import checks

from .verify import check_report


def add_commands(group):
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
