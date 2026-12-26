"""Observe SSH hosts independently of any project binding."""

from pathlib import Path

from ori_check.profile import config_path

from . import live, table


def add_commands(group, command):
    actions = group.add_subparsers(required=True)
    status = command(actions, "status", "Show live checks and scans on SSH hosts", live.status)
    status.add_argument("host", nargs="?", help="show stages for a configured name or SSH target")
    status.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    status.add_argument("--watch", action="store_true", help="refresh every two seconds")
    status.set_defaults(display=table.display_status)
