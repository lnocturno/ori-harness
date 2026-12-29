"""Start or continue an audit of pinned project sources."""

from ori.investigation import cli

from . import repair


def add_commands(group):
    actions = cli.commands(group, "audit")
    cli.commands(actions.add_parser("fix", help=repair.__doc__), "fix")
