"""Register the MR command tree and dispatch queue and review operations."""

import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import ori.mr.fix as mr_fix
import ori.mr.publish as mr_publication
import ori.mr.queues as mr_queues
import ori.mr.review.passes as mr_passes
import ori.mr.state as mr_journal
import ori.mr.status as mr_status
import ori.mr.table as mr_table
from ori.common.cli import command
from ori.common.git import CheckBlocked, CheckError
from ori.mr.forge.bind import checkout_root, open_forge, projects, review_messages
from ori.mr.inventory import Inventory, sync
from ori.mr.monitor import Monitor
from ori.mr.review.findings import render_thread
from ori.mr.review.session import Review
from ori.mr.table import freshness
from ori.project import registry as project_registry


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
    if label := freshness(result.get("projects", [result])):
        print(label.removeprefix(" · "))
    for error in result["errors"]:
        label = error.get("project_name", "")
        label += error.get("reference", "")
        print(f"{label}: {error['error']}", file=sys.stderr)


def print_payload(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))


def add_commands(group):
    actions = group.add_subparsers(dest="command", required=True)

    def subgroup(name, help_text):
        parser = actions.add_parser(name, help=help_text)
        return parser.add_subparsers(dest="command", required=True)

    mr_fix.add_commands(subgroup("fix", "respond to agent findings as the author"),
                        print_payload)
    monitor = subgroup("monitor", "inspect and coordinate review queues")
    review = subgroup("review", "review a specific merge or pull request")
    review_commands(monitor, review)
    publication = subgroup("publish", "publish a checked branch or verify a publication")

    status = command(actions, "status",
                     "Show open merge requests and pull requests across projects", mr_status.status)
    status.add_argument("--mine", action="store_true", help="only requests you authored")
    status.add_argument("--project", help="only this registered project")
    status.add_argument("--refresh", action="store_true", help="refresh from the forge first")
    status.set_defaults(display=mr_table.display)
    refresh = command(actions, "sync", "Refresh the shared project inventory", sync)
    refresh.add_argument("--project", help="only this registered project")
    refresh.set_defaults(display=mr_table.display_sync)

    prepare = command(publication, "prepare", "Pin a publication plan (save with --json)",
                      mr_publication.run)
    prepare.add_argument("--source", help="default: checked-out local branch")
    prepare.add_argument("--target", help="default: bound project base branch")
    prepare.add_argument("--head", help="require this exact source SHA")

    publish = command(publication, "submit", "Push a branch and open or reuse its request",
                      mr_publication.run)
    publish.add_argument("--title", required=True)
    publish.add_argument("--description-file", type=Path, required=True)
    state = publish.add_mutually_exclusive_group()
    state.add_argument("--draft", dest="draft", action="store_true")
    state.add_argument("--ready", dest="draft", action="store_false")
    publish.set_defaults(draft=None)
    publish.add_argument("--report-dir", type=Path, required=True, help="passing ori check report")
    publish.add_argument("--fix-snapshot", help="guard an update with ori mr fix threads")
    publish.add_argument("--rewrite-from", metavar="SHA",
                         help="expected remote source SHA before authorized series rewrite")

    verify = command(publication, "verify", "Read back an attempt without publishing",
                     mr_publication.run)
    for parser in (publish, verify):
        parser.add_argument("--plan", type=Path, required=True,
                            help="saved ori mr publish prepare --json")
    for parser in (prepare, publish, verify):
        parser.add_argument("--repository", type=Path, help="bound checkout (default: cwd)")


def review_commands(monitor, review):
    def add(name, description, *, display=print_payload, journal=True):
        actions = monitor if name in {"scan", "next", "status", "release"} else review
        parser = command(actions, name, description, run)
        parser.set_defaults(display=display)
        scope = parser
        if name in ("next", "status"):
            scope = parser.add_mutually_exclusive_group()
            scope.add_argument("--all", action="store_true", help="use all monitored projects")
        if name != "series-brief":
            scope.add_argument("--repository", type=Path, help="bound checkout (default: cwd)")
        if journal:
            parser.add_argument("--database", type=Path, help="override the shared review journal")
        return parser

    inventory = add("file-coverage", "summarize a local pinned diff offline", journal=False)
    inventory.add_argument("base")
    inventory.add_argument("head")
    inventory.add_argument("--reports-stdin", action="store_true", help="read JSON file reports")
    add("series-brief", "read a pass plan on stdin and print its cause index", journal=False)
    scan = add("scan", "list opened non-draft MRs and review decisions")
    scan.add_argument("--summary", action="store_true", help="omit discussions from the inventory")
    take = add("next", "claim the first available MR and return its context")
    take.add_argument("--skip-iid", type=int, action="append", default=[],
                      help="skip an MR for this walk only (repeatable)")
    take.add_argument("--cursor", help="resume this poll using the cursor from next --all")
    for parser in (scan, take):
        parser.add_argument("--review-existing", action="store_true", help="include baseline MRs")
        parser.add_argument("--include-own", action="store_true", help="also review your own MRs")
    status = add("status", "show coordinators and all open non-draft MRs", display=print_status)
    status.add_argument("--refresh", action="store_true", help="refresh from the forge first")
    start = add("start", "claim the current MR and return its review context")
    start.add_argument("iid", type=int)
    start.add_argument("--version", help="require version.id from the queued review")
    show = add("show", "refresh one MR and its discussion history")
    show.add_argument("iid", type=int)
    show.add_argument("--token", help="renew this chat's claim on the current diff")
    start.add_argument(
        "--again",
        action="store_true",
        help="start a fresh full review of the specified version",
    )
    repeat = add("repeat", "review changes since the last completed version")
    repeat.add_argument("iid", type=int)
    repeat.add_argument("version", help="version.id from the current snapshot")
    repeat.add_argument("--token", help="switch this chat's active claim to incremental review")
    for parser in (start, repeat, take):
        parser.add_argument("--worker", help="chat label shown in status")
    promote = add("promote-full", "expand an incremental review to the full MR")
    promote.add_argument("iid", type=int)
    promote.add_argument("--token", required=True)
    for name in ("plan-passes", "record-pass"):
        passes = add(name, "record reviewer assignments or a returned result")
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
    decide = add("decide", "save candidate decisions from JSON on stdin")
    decide.add_argument("iid", type=int)
    decide.add_argument("--token", required=True)
    release = add("release", "release an unfinished review")
    release.add_argument("iid", type=int)
    release.add_argument("token")
    complete = add("complete", "record a completed review of the current diff")
    complete.add_argument("iid", type=int)
    complete.add_argument("version", help="version.id from the reviewed snapshot")
    complete.add_argument("--token", required=True, help="this chat's review claim")
    complete.add_argument("--keep-open", action="append", default=[], metavar="THREAD",
                          help="keep a fixed or withdrawn thread open (repeatable)")
    complete.add_argument(
        "--threads-at",
        required=True,
        help="acknowledge inspected threads and publish a status note when clear",
    )
    add("format-finding", "render a finding offline in the project language",
        display=lambda result: print(result["body"]), journal=False)
    preview = add("preview-thread", "render an anchored draft without posting", journal=False)
    preview.add_argument("iid", type=int)
    preview.add_argument("diff_id", help="diff.id from the request snapshot")
    publish = add("publish-thread", "publish a finding from JSON on stdin")
    publish.add_argument("iid", type=int)
    publish.add_argument("--token", required=True)
    publish.add_argument("--discussion-at", required=True, help="digest from claimed show")
    for name in ("reply", "resolve", "thread-verdict"):
        followup = add(name, f"{name} an open registered agent thread")
        followup.add_argument("iid", type=int)
        followup.add_argument("discussion")
        followup.add_argument("--token", required=True)
        if name in {"reply", "thread-verdict"}:
            followup.add_argument("--seen-at", required=True, help="discussion snapshot from show")
        if name == "reply":
            followup.add_argument("--model", help="verified ID of the model that wrote this reply")
    discard = add("discard-publication", "withdraw a verified unsent draft")
    discard.add_argument("iid", type=int)
    discard.add_argument("marker")
    discard.add_argument("--token", required=True)


def run(args):
    if args.command == "start" and args.again and args.version is None:
        raise CheckError("start --again requires --version VERSION_ID")
    if args.command == "next":
        if args.all and args.skip_iid:
            raise CheckError("use --cursor instead of --skip-iid with --all")
        if not args.all and args.cursor is not None:
            raise CheckError("--cursor requires next --all")
    try:
        result = dispatch(args)
    except sqlite3.Error as exc:
        raise CheckBlocked(f"cannot access review journal: {exc}") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise CheckError(str(exc)) from exc

    # A claim is live even when an earlier queue was unavailable.
    incomplete = result.get("errors") and not result.get("claimed")
    return dict(status="INCOMPLETE" if incomplete else "PASS", **result)


def journal(args):
    path = args.database or mr_journal.state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    return closing(sqlite3.connect(path, timeout=30))


def dispatch(args):
    if args.command == "status":
        return mr_queues.status(args)
    if getattr(args, "all", False):
        registry = project_registry.load()
        with journal(args) as db:
            return mr_queues.walk(
                db, registry, database=args.database, cursor=args.cursor, worker=args.worker,
                include_own=args.include_own, review_existing=args.review_existing,
            )

    if args.command == "series-brief":
        return mr_passes.series_brief(json.load(sys.stdin))
    repo = args.repository or Path.cwd()
    if args.command == "format-finding":
        project = projects.select(checkout_root(repo), capability="review")
        return dict(body=review_messages(project).format_finding(json.load(sys.stdin)))
    if args.command == "file-coverage":
        reports = json.load(sys.stdin) if args.reports_stdin else []
        if not isinstance(reports, list):
            raise CheckError("expected a list of file reports")
        paths = mr_passes.changed_paths(checkout_root(repo), args.base, args.head)
        return mr_passes.file_coverage(paths, reports)

    project, api = open_forge(repo, "review")
    if args.command == "preview-thread":
        return render_thread(api, review_messages(project), args.iid, args.diff_id,
                             json.load(sys.stdin))
    # Resolve the local policy before taking a claim.
    snapshot = args.command in {"start", "next", "repeat", "show"}
    context = project.review_context() if snapshot else None
    with journal(args) as db:
        review = Review(api, db, review_messages(project), kernel_review=project.kernel_review)
        result = review_action(review, project, args)
    if context and (args.command == "show" or result["claimed"]):
        result.update(context)
    return result


def review_action(review, project, args):
    if args.command == "scan":
        return Monitor(review).scan(args.summary, args.review_existing,
                                    include_own=args.include_own)
    if args.command == "next":
        return Monitor(review).take_next(review_existing=args.review_existing,
                                         include_own=args.include_own, worker=args.worker,
                                         cache=Inventory(review.api.repo, project, args.database),
                                         skip_iids=set(args.skip_iid))
    if args.command == "start":
        return review.start(args.iid, args.version, again=args.again, worker=args.worker)
    if args.command == "show":
        return review.show(args.iid, args.token)
    if args.command == "repeat":
        return review.claim(args.iid, args.version, repeat=True, token=args.token,
                             worker=args.worker)
    if args.command == "promote-full":
        return review.promote_full(args.iid, args.token)
    if args.command == "plan-passes":
        return review.review_passes(args.iid, args.token, scope=args.scope)
    if args.command == "record-pass":
        report = mr_passes.report_fields(json.load(sys.stdin))
        return review.review_passes(
            args.iid,
            args.token,
            role=args.role,
            agent=args.agent,
            models=args.model,
            **report,
        )
    if args.command == "decide":
        return review.decide(args.iid, args.token, json.load(sys.stdin))
    if args.command == "release":
        return review.release(args.iid, args.token)
    if args.command == "complete":
        return review.complete(
            args.iid, args.version, args.token, args.threads_at, keep_open=args.keep_open
        )
    if args.command == "publish-thread":
        return review.publish_thread(
            args.iid, args.token, args.discussion_at, json.load(sys.stdin)
        )
    if args.command == "reply":
        return review.update_thread(
            args.iid, args.token, args.discussion, sys.stdin.read(),
            model=args.model, seen_at=args.seen_at,
        )
    if args.command == "thread-verdict":
        return review.update_thread(args.iid, args.token, args.discussion,
                                     verdict=json.load(sys.stdin), seen_at=args.seen_at)
    if args.command == "resolve":
        return review.update_thread(args.iid, args.token, args.discussion)
    if args.command == "discard-publication":
        return review.discard_publication(args.iid, args.token, args.marker)
    raise CheckError(f"unknown review action: {args.command}")
