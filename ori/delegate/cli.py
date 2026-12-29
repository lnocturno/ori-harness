"""Delegate a task in a private snapshot."""

import json
import sqlite3
import subprocess
import sys

from ori.agents import execution
from ori.common.git import CheckBlocked, CheckError
from ori.project.selection import arguments

from .jobs import compact, dispatch


def add_commands(parser):
    parser.set_defaults(entrypoint=main)
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run", help="read a task on stdin")
    execution.arguments(run)
    run.add_argument(
        "--chat",
        action="store_true",
        help="read a complete $ori-delegate invocation or a Codex content array",
    )
    source = arguments(run)
    run.add_argument("--ref", metavar="REV", help="local commit (default: HEAD)")
    source.add_argument("--no-repo", action="store_true")
    run.add_argument("--mode", choices=("read-only", "edit"), default="read-only")
    status = commands.add_parser("status", help="list open jobs or show a single job")
    selection = status.add_mutually_exclusive_group()
    selection.add_argument("id", nargs="?")
    selection.add_argument("--all", action="store_true", help="include completed jobs")
    resume = commands.add_parser("resume", help="continue on the saved snapshot")
    resume.add_argument("id")
    submit = commands.add_parser("submit", help="read a native agent's response on stdin")
    submit.add_argument("id")
    execution.submission(submit)
    for sub in (run, status, resume, submit):
        sub.add_argument(
            "--compact", action="store_true", help="omit metadata, keep the full answer"
        )


def main(args):
    try:
        if args.action in ("run", "submit") and hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", newline="")
        result = dispatch(args, sys.stdin)
        if args.compact or getattr(args, "chat", False):
            if isinstance(result, dict):
                result = compact(result)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (CheckBlocked, CheckError, OSError, ValueError, sqlite3.Error,
            subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
