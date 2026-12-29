"""Observe SSH hosts independently of any project binding."""

from pathlib import Path

from ori.check.hosts import config_path
from ori.common.cli import command

from . import config, doctor, live, stats


def add_commands(group):
    actions = group.add_subparsers(required=True)
    show = command(actions, "config", "Show configured SSH hosts and per-run limits", config.config)
    show.add_argument("host", nargs="?", help="configured host name")
    show.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    show.set_defaults(view="ori.host.table.display_config")

    inspect = command(actions, "doctor", "Check project and OSA-K readiness", doctor.doctor)
    inspect.add_argument("host", nargs="?", help="configured host name")
    inspect.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    inspect.add_argument("--project", help="evaluate one registered project's requirements")
    inspect.add_argument("--osak", action="store_true", help="show installed analyzer versions")
    inspect.add_argument("--extended", action="store_true",
                         help="compare missing dependencies or show full analyzer details")

    inspect.set_defaults(view="ori.host.diagnostics.display", view_errors=True)

    status = command(actions, "status", "Show live checks and scans on SSH hosts", live.status)
    status.add_argument("host", nargs="?", help="show stages for a configured host name")
    status.add_argument("--config", type=Path, default=config_path(), help="host configuration")
    status.add_argument("--watch", action="store_true", help="refresh every two seconds")
    status.set_defaults(view="ori.host.table.display_status")

    report = command(actions, "stats", "Summarize recorded check and scan telemetry", stats.stats)
    report.set_defaults(view="ori.host.table.display_stats")
    report.add_argument("--since", default="7d", help="time window, e.g. 30m, 24h, 7d (default)")
    report.add_argument("--project", help="show one project, retaining other runs as load")
    report.add_argument("--runs", nargs="?", const="all", choices=("all", "failed"),
                        help="list local reports, newest first (default all)")
    report.add_argument("--stages", action="store_true", help="compare stage times and resources")
    report.add_argument("--hourly", action="store_true", help="show host samples by hour")
