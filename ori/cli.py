"""Run ORI project, development and review commands."""

import argparse
import json
import sqlite3
import subprocess
from importlib import import_module

from ori.common.git import CheckBlocked, CheckError
from ori.common.output import print_result

COMMANDS = {
    "project": "inspect projects, skills and local readiness",
    "branch": "deliver or integrate a topic",
    "snapshot": "verify or recover a worktree",
    "storage": "show local databases, workspaces and report sizes",
    "report": "inspect worker evidence",
    "journal": "manage project observations and findings",
    "mr": "manage merge or pull requests",
    "host": "inspect SSH hosts and runs",
    "check": "run lint, builds and tests on one SSH host",
    "osak": "run OSA-K analyzers on a bound project",
    "audit": "investigate a revision, triage findings or prepare fixes",
    "delegate": "delegate a task in a private snapshot",
}


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message):
        raise CheckError(f"{self.prog}: {message}")


def parse_args(argv):
    parser = Parser(prog="ori", description=__doc__)
    groups = parser.add_subparsers(required=True)
    for name, description in COMMANDS.items():
        group = groups.add_parser(name, help=description, description=description)
        if argv and name == argv[0]:
            import_module(f"ori.{name}.cli").add_commands(group)
    args = parser.parse_args(argv)
    # A group with a default action must not consume flags for a different action.
    if (action := getattr(args, "subcommand", None)) and argv[1] != action:
        raise CheckError(f"ori {argv[0]} {action}: put options after {action}")
    return args


def main(argv):
    display = print_result
    try:
        args = parse_args(argv)
    except CheckError as exc:
        # Even a malformed request can ask for a machine-readable diagnostic.
        result = dict(status="FAIL", errors=[str(exc)])
        machine = "--json" in argv
    else:
        if hasattr(args, "entrypoint"):
            return args.entrypoint(args)
        machine = args.json
        result = execute(args)
        key = "display" if result["status"] in ("PASS", "INCOMPLETE") else "display_failure"
        display = getattr(args, key, print_result)
    if machine:
        print(json.dumps(result, sort_keys=True))
    else:
        display(result)
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "BLOCKED": 2}[result["status"]]


def execute(args):
    try:
        if hasattr(args, "view") and not args.json:
            module, name = args.view.rsplit(".", 1)
            try:
                args.display = getattr(import_module(module), name)
                if getattr(args, "view_errors", False):
                    args.display_failure = args.display
            except ImportError as exc:
                if (exc.name or "").split(".")[0] != "rich":
                    raise
                raise ValueError("Install Rich from requirements.txt or use --json") from exc
        return args.handler(args)
    except CheckError as exc:
        return dict(status="FAIL", errors=[str(exc)])
    except (CheckBlocked, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return dict(status="BLOCKED", errors=[str(exc)])
