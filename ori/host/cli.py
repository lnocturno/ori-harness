"""Observe SSH hosts independently of any project binding."""

from pathlib import Path

from ori.check.profile import config_path
from ori.common.cli import command

from . import config, doctor, live, stats, table


def add_commands(group):
    actions = group.add_subparsers(required=True)
    show = command(actions, "config", "Show configured host routes and limits", config.config)
    show.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    show.add_argument("--profile", help="limit the view to one profile and its hosts")
    show.add_argument("--extended", action="store_true", help="query live capacity over SSH")
    show.set_defaults(display=config.display)

    inspect = command(actions, "doctor", "Check SSH access and host capacity", doctor.doctor)
    inspect.add_argument("host", nargs="?", help="configured name or SSH target")
    inspect.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    inspect.add_argument("--extended", action="store_true", help="show system and tool details")
    inspect.set_defaults(display=doctor.display)

    status = command(actions, "status", "Show live checks and scans on SSH hosts", live.status)
    status.add_argument("host", nargs="?", help="show stages for a configured name or SSH target")
    status.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    status.add_argument("--watch", action="store_true", help="refresh every two seconds")
    status.set_defaults(display=table.display_status)

    report = command(actions, "stats", "Summarize local check and scan reports", stats.stats)
    report.add_argument("--since", default="7d", help="time window, e.g. 30m, 24h, 7d (default)")
    report.add_argument("--hourly", action="store_true", help="show host samples by hour")
