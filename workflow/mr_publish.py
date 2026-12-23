#!/usr/bin/env python3
"""Pin and publish a local branch on the bound project forge."""

import argparse
import fcntl
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import mr_publication  # noqa: E402
from git_ops import CheckBlocked, CheckError  # noqa: E402
from mr_forge import open_forge  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("prepare", help="print the pinned publication plan as JSON")
    inspect.add_argument("--source", help="default: checked-out local branch")
    inspect.add_argument("--target", help="default: bound project base branch")
    inspect.add_argument("--head", help="require this exact source SHA")
    confirm = commands.add_parser("verify", help="read back an attempt without publishing")
    confirm.add_argument("--plan", type=Path, required=True)
    send = commands.add_parser("publish", help="verify a saved plan and publish its source SHA")
    send.add_argument("--plan", type=Path, required=True)
    send.add_argument("--title", required=True)
    send.add_argument("--description-file", type=Path, required=True)
    state = send.add_mutually_exclusive_group()
    state.add_argument("--draft", dest="draft", action="store_true")
    state.add_argument("--ready", dest="draft", action="store_false")
    send.set_defaults(draft=None)
    send.add_argument("--report-dir", type=Path, required=True)
    send.add_argument("--rewrite-from", metavar="SHA",
                      help="expected remote source SHA before authorized series rewrite")
    args = parser.parse_args()
    try:
        project, api = open_forge(args.repo, "publish")
        required = project.required_check
        if args.command == "prepare":
            target = args.target if args.target is not None else project.base_branch
            result = mr_publication.prepare(api, args.source, target, args.head)
            result.update(guide=project.guide("publish"), required_check=required)
        else:
            with args.plan.open() as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                plan = json.load(stream)
                if plan["required_check"] != required:
                    raise CheckError("publication policy changed")
                attempt = args.plan.with_name(args.plan.name + ".attempt")
                if args.command == "verify":
                    result = mr_publication.verify(api, plan, attempt)
                else:
                    result = mr_publication.publish(
                        api, plan, args.title, args.description_file.read_text(),
                        attempt=attempt, draft=args.draft, folder=args.report_dir,
                        rewrite_from=args.rewrite_from,
                    )
        print(json.dumps(result, ensure_ascii=False))
    except (CheckError, CheckBlocked, OSError, subprocess.SubprocessError,
            ValueError, KeyError, TypeError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
