#!/usr/bin/env python3
"""Inventory open requests and remember which revisions have been reviewed."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import mr_passes
import mr_queues
import project_registry
from mr_findings import render_thread
from mr_forge import checkout_root, open_forge, projects, review_messages
from mr_review import Monitor


def status_table(status):
    rows = [("MR", "VERSION", "WORKER", "MODE", "PASSES", "ELAPSED", "STATE")]
    now = int(time.time())
    for item in status["merge_requests"]:
        job = item["assignment"] or {}
        state = item["reason"]
        progress = elapsed = "-"
        version = str(item["version"] or "-")
        if job:
            done = len(job["completed_roles"])
            pending = job["pending_roles"]
            if done or pending:
                progress = f"{done}/{done + len(pending)}"
            if job["started_at"] is not None:
                elapsed = f"{max(0, now - job['started_at']) // 60}m"
            if not job["current"]:
                version = f"{job['version']}->{version}"
                state = "awaiting release"
            elif state == "in_progress":
                state = job["next_action"]
                if pending:
                    state = "pending " + ",".join(pending)
        rows.append((item["reference"], version, job.get("worker") or "-",
                     job.get("action") or item["action"] or "-", progress, elapsed, state))
    if "projects" in status:
        names = ["PROJECT", *(item["project_name"] for item in status["merge_requests"])]
        rows = [(name, *row) for name, row in zip(names, rows)]
    widths = [max(map(len, column)) for column in zip(*rows)]
    return "\n".join("  ".join(value.ljust(w) for value, w in zip(row, widths)).rstrip()
                     for row in rows)


def print_status(result):
    print(status_table(result))
    for error in result["errors"]:
        label = error.get("project_name", "")
        label += error.get("reference", "")
        print(f"{label}: {error['error']}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, help="bound checkout (default: current directory)")
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    parser.add_argument("--database", type=Path, default=state / "ori-mr-monitor/reviews.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser("file-coverage", help="summarize a local pinned diff offline")
    inventory.add_argument("base")
    inventory.add_argument("head")
    inventory.add_argument("--reports-stdin", action="store_true", help="read JSON file reports")
    commands.add_parser(
        "series-brief", help="read a pass plan on stdin and print its cause index offline"
    )
    scan = commands.add_parser("scan", help="list opened non-draft MRs and review decisions")
    scan.add_argument("--summary", action="store_true", help="omit discussions from the inventory")
    take = commands.add_parser("next", help="claim the first available MR and return its context")
    take.add_argument("--skip-iid", type=int, action="append", default=[],
                      help="skip an MR for this walk only (repeatable)")
    take.add_argument("--cursor", help="resume this poll using the cursor from next --all")
    for command in (scan, take):
        command.add_argument("--review-existing", action="store_true", help="include baseline MRs")
        command.add_argument("--include-own", action="store_true", help="also review your own MRs")
    status = commands.add_parser("status", help="show coordinators and all open non-draft MRs")
    status.add_argument("--json", action="store_true", help="print structured queue status")
    for command in (take, status):
        command.add_argument("--all", action="store_true", help="use all monitored projects")
    start = commands.add_parser("start", help="claim the current MR and return its review context")
    start.add_argument("iid", type=int)
    start.add_argument("--version", help="require version.id from the queued review")
    show = commands.add_parser("show", help="refresh one MR and its discussion history")
    show.add_argument("iid", type=int)
    show.add_argument("--token", help="renew this chat's claim on the current diff")
    start.add_argument(
        "--again",
        action="store_true",
        help="manually resume a stopped review or repeat a completed review",
    )
    repeat = commands.add_parser("repeat", help="review changes since the last completed version")
    repeat.add_argument("iid", type=int)
    repeat.add_argument("version", help="version.id from the current snapshot")
    repeat.add_argument("--token", help="switch this chat's active claim to incremental review")
    for command in (start, repeat, take):
        command.add_argument("--worker", help="chat label shown in status")
    promote = commands.add_parser(
        "promote-full", help="expand an incremental review to the full MR"
    )
    promote.add_argument("iid", type=int)
    promote.add_argument("--token", required=True)
    for name in ("plan-passes", "pass-result"):
        passes = commands.add_parser(name, help="record reviewer assignments or a returned result")
        passes.add_argument("iid", type=int)
        passes.add_argument("--token", required=True)
        if name == "plan-passes":
            passes.add_argument("scope", choices=("standard", "kernel", "empty"))
        else:
            passes.add_argument("role")
            passes.add_argument("agent", help="returned subagent ID")
            passes.add_argument(
                "--model", action="append", help="verified reviewer model ID (repeatable)"
            )
    decide = commands.add_parser("decide", help="save candidate decisions from JSON on stdin")
    decide.add_argument("iid", type=int)
    decide.add_argument("--token", required=True)
    block = commands.add_parser("block-policy", help="park an incomplete review after cyber_policy")
    block.add_argument("iid", type=int)
    block.add_argument("roles", nargs="+", help="assignments stopped with cyber_policy")
    block.add_argument("--token", required=True)
    notice = commands.add_parser(
        "take-policy-notice", help="take a pending notice for chat delivery"
    )
    notice.add_argument("iid", type=int)
    notice.add_argument("revision", help="revision key returned by block-policy or scan")
    release = commands.add_parser("release", help="release an unfinished review")
    release.add_argument("iid", type=int)
    release.add_argument("token")
    complete = commands.add_parser("complete", help="record a completed review of the current diff")
    complete.add_argument("iid", type=int)
    complete.add_argument("version", help="version.id from the reviewed snapshot")
    complete.add_argument("--token", required=True, help="this chat's review claim")
    complete.add_argument("--keep-open", action="append", default=[], metavar="THREAD",
                          help="acknowledge a fixed thread with outstanding questions (repeatable)")
    complete.add_argument(
        "--threads-at",
        required=True,
        help="acknowledge inspected threads and publish a status note when clear",
    )
    commands.add_parser("format-finding", help="render a finding offline in the project language")
    preview = commands.add_parser("preview-thread", help="render an anchored draft without posting")
    preview.add_argument("iid", type=int)
    preview.add_argument("diff_id", help="diff.id from the request snapshot")
    publish = commands.add_parser("publish-thread", help="publish a finding from JSON on stdin")
    publish.add_argument("iid", type=int)
    publish.add_argument("--token", required=True)
    publish.add_argument("--discussion-at", required=True, help="digest from claimed show")
    for name in ("reply", "resolve", "thread-verdict"):
        followup = commands.add_parser(name, help=f"{name} an open registered agent thread")
        followup.add_argument("iid", type=int)
        followup.add_argument("discussion")
        followup.add_argument("--token", required=True)
        if name in {"reply", "thread-verdict"}:
            followup.add_argument("--seen-at", required=True, help="discussion snapshot from show")
        if name == "reply":
            followup.add_argument("--model", help="verified ID of the model that wrote this reply")
    discard = commands.add_parser("discard-publication", help="withdraw a verified unsent draft")
    discard.add_argument("iid", type=int)
    discard.add_argument("marker")
    discard.add_argument("--token", required=True)
    args = parser.parse_args()
    if args.command == "start" and args.again and args.version is None:
        parser.error("start --again requires --version VERSION_ID")
    if getattr(args, "all", False) and args.repo is not None:
        parser.error("--all cannot be combined with --repo")
    if args.command == "next":
        if args.all and args.skip_iid:
            parser.error("use --cursor instead of --skip-iid with --all")
        if not args.all and args.cursor is not None:
            parser.error("--cursor requires next --all")
    try:
        if getattr(args, "all", False):
            registry = project_registry.load()
            args.database.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(args.database, timeout=30)) as db:
                if args.command == "status":
                    result = mr_queues.walk(db, registry, status=True)
                    if not args.json:
                        print_status(result)
                        return
                else:
                    result = mr_queues.walk(
                        db, registry, cursor=args.cursor, worker=args.worker,
                        include_own=args.include_own, review_existing=args.review_existing,
                    )
            print(json.dumps(result, ensure_ascii=False))
            return
        args.repo = args.repo or Path.cwd()
        if args.command == "format-finding":
            project = projects.select(checkout_root(args.repo), capability="review")
            print(review_messages(project).format_finding(json.load(sys.stdin)))
            return
        if args.command == "series-brief":
            print(json.dumps(mr_passes.series_brief(json.load(sys.stdin)), ensure_ascii=False))
            return
        if args.command == "file-coverage":
            reports = json.load(sys.stdin) if args.reports_stdin else []
            if not isinstance(reports, list):
                raise ValueError("expected a list of file reports")
            paths = mr_passes.changed_paths(checkout_root(args.repo), args.base, args.head)
            print(json.dumps(mr_passes.file_coverage(paths, reports)))
            return
        project, api = open_forge(args.repo, "review")
        # Resolve the local policy before taking a claim.
        snapshot = args.command in {"start", "next", "repeat", "show"}
        review = project.review_context() if snapshot else None
        if args.command == "preview-thread":
            result = render_thread(api, review_messages(project), args.iid, args.diff_id,
                                   json.load(sys.stdin))
            print(json.dumps(result, ensure_ascii=False))
            return
        args.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(args.database, timeout=30)) as db:
            monitor = Monitor(api, db, review_messages(project),
                              kernel_review=project.kernel_review)
            if args.command == "scan":
                result = monitor.scan(
                    args.summary, args.review_existing, include_own=args.include_own
                )
            elif args.command == "next":
                result = monitor.take_next(review_existing=args.review_existing,
                                           include_own=args.include_own, worker=args.worker,
                                           skip_iids=set(args.skip_iid))
            elif args.command == "status":
                result = monitor.status()
                if not args.json:
                    print_status(result)
                    return
            elif args.command == "start":
                result = monitor.start(args.iid, args.version, again=args.again, worker=args.worker)
            elif args.command == "show":
                result = monitor.show(args.iid, args.token)
            elif args.command == "repeat":
                result = monitor.claim(args.iid, args.version, repeat=True, token=args.token,
                                       worker=args.worker)
            elif args.command == "promote-full":
                result = monitor.promote_full(args.iid, args.token)
            elif args.command == "plan-passes":
                result = monitor.review_passes(args.iid, args.token, scope=args.scope)
            elif args.command == "pass-result":
                report = mr_passes.report_fields(json.load(sys.stdin))
                result = monitor.review_passes(
                    args.iid,
                    args.token,
                    role=args.role,
                    agent=args.agent,
                    models=args.model,
                    **report,
                )
            elif args.command == "decide":
                result = monitor.decide(args.iid, args.token, json.load(sys.stdin))
            elif args.command == "block-policy":
                result = monitor.block_policy(args.iid, args.token, args.roles)
            elif args.command == "take-policy-notice":
                result = monitor.take_policy_notice(args.iid, args.revision)
            elif args.command == "release":
                result = monitor.release(args.iid, args.token)
            elif args.command == "complete":
                result = monitor.complete(
                    args.iid, args.version, args.token, args.threads_at, keep_open=args.keep_open
                )
            elif args.command == "publish-thread":
                result = monitor.publish_thread(
                    args.iid, args.token, args.discussion_at, json.load(sys.stdin)
                )
            elif args.command == "reply":
                result = monitor.update_thread(
                    args.iid, args.token, args.discussion, sys.stdin.read(),
                    model=args.model, seen_at=args.seen_at,
                )
            elif args.command == "thread-verdict":
                result = monitor.update_thread(args.iid, args.token, args.discussion,
                                               verdict=json.load(sys.stdin), seen_at=args.seen_at)
            elif args.command == "resolve":
                result = monitor.update_thread(args.iid, args.token, args.discussion)
            elif args.command == "discard-publication":
                result = monitor.discard_publication(args.iid, args.token, args.marker)
        if review and (args.command == "show" or result["claimed"]):
            result.update(review)
        json.dump(result, sys.stdout, ensure_ascii=False)
        print()
    except (
        ValueError,
        KeyError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"ori-mr-monitor: {exc}\n")


if __name__ == "__main__":
    main()
