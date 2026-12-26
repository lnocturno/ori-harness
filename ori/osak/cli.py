"""Select analyzers for standalone OSA-K runs."""

import argparse
import re

from ori.check.cli import run_commands


def checks(value):
    names = value.split(",")
    if len(names) != len(set(names)) or not all(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", n) for n in names
    ):
        raise argparse.ArgumentTypeError("use distinct comma-separated check names")
    return names


def add_commands(group):
    run_commands(group, osak=True, options=scan_options)


def scan_options(p):
    p.add_argument(
        "--only",
        type=checks, metavar="NAME[,NAME...]",
        help="run only the named OSA-K analyzers (default: all enabled)",
    )
