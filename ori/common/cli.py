"""Arguments shared by result-producing commands."""

from pathlib import Path

from .git import git


def root(args):
    directory = args.repository or Path.cwd()
    return Path(git(directory, "rev-parse", "--show-toplevel").stdout.rstrip("\n")).resolve()


def command(group, name, help_text, handler):
    parser = group.add_parser(name, help=help_text, description=help_text)
    parser.add_argument("--json", action="store_true", help="print a machine-readable result")
    parser.set_defaults(handler=handler)
    return parser
