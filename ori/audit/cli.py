"""Start or continue an audit of pinned project sources."""

from ori.investigation import cli


def add_commands(group):
    cli.commands(group, "audit")
