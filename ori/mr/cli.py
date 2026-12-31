"""Register the MR command tree and dispatch queue and review operations."""

import json
import sqlite3
import sys
from pathlib import Path

import ori.mr.autofix as mr_autofix
import ori.mr.dispatcher.cli as mr_dispatcher
import ori.mr.fix as mr_fix
import ori.mr.publish as mr_publication
import ori.mr.queues as mr_queues
import ori.mr.review.passes as mr_passes
import ori.mr.review.publication as review_publication
import ori.mr.review.tasks as mr_tasks
import ori.mr.review.triage as mr_triage
import ori.mr.state as mr_journal
import ori.mr.status as mr_status
from ori.agents.codex.runs import reviewer_evidence, reviewer_model
from ori.common.cli import command
from ori.common.git import CheckBlocked, CheckError
from ori.mr.forge.bind import open_forge, projects, review_messages
from ori.mr.inventory import Inventory, sync
from ori.mr.monitor import Monitor
from ori.mr.review.findings import render_thread
from ori.mr.review.session import Review
from ori.project import registry as project_registry
from ori.project import selection


def print_payload(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))


def add_commands(group):
    actions = group.add_subparsers(dest="command", required=True)

    def subgroup(name, help_text):
        parser = actions.add_parser(name, help=help_text)
        return parser.add_subparsers(dest="command", required=True)

    mr_dispatcher.add_commands(actions.add_parser(
        "dispatcher", help="schedule and reconcile local review and author chats"
    ))
    mr_fix.add_commands(subgroup("fix", "address review findings, CI failures and rebases"),
                        print_payload)
    autofix = subgroup("autofix", "manage local autofix selection for individual requests")
    for action in ("enable", "disable"):
        parser = command(autofix, action, f"{action} autofix for this request", mr_autofix.change)
        parser.add_argument("iid", type=int)
        selection.arguments(parser)
        parser.set_defaults(display=print_payload)
    monitor = subgroup("monitor", "inspect and coordinate review queues")
    review = subgroup("review", "review a specific merge or pull request")
    review_commands(monitor, review)
    publication = subgroup("publish", "publish a checked branch or verify a publication")

    for parent, description in (
        (actions, "Show your open requests, feedback and autofixes"),
        (review, "Show review progress for all authors in monitored projects"),
    ):
        status = command(parent, "status", description, mr_status.status)
        status.add_argument("--project", help="only this registered project")
        status.add_argument("iid", nargs="?", type=int, help="request details (requires --project)")
        status.add_argument("--refresh", action="store_true", help="refresh from the forge once")
        status.add_argument("--watch", action="store_true", help="watch local changes every 5s")
        status.set_defaults(view="ori.mr.table.display", reviews=parent is review,
                            entrypoint=mr_status.show)
    refresh = command(actions, "sync", "Refresh the shared project inventory", sync)
    refresh.add_argument("--project", help="only this registered project")
    refresh.set_defaults(view="ori.mr.table.display_sync")

    prepare = command(publication, "prepare", "Pin a publication plan (save with --json)",
                      mr_publication.run)
    prepare.add_argument("--source", help="local branch (required with --project)")
    prepare.add_argument("--autofix-topic", help="isolated local branch for an author update")
    prepare.add_argument("--target", help="default: bound project base branch")
    prepare.add_argument("--head", help="require this exact source SHA")

    publish = command(publication, "submit", "Push a branch and open or reuse its request",
                      mr_publication.run)
    text = publish.add_argument_group("request text (supply both to create or refresh)")
    text.add_argument("--title", help="request title")
    text.add_argument("--description-file", type=Path, help="Markdown body")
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
        selection.arguments(parser)


def review_commands(monitor, review):
    def add(name, description, *, display=print_payload):
        actions = monitor if name in {"scan", "next", "release"} else review
        parser = command(actions, name, description, run)
        parser.set_defaults(display=display)
        scope = selection.arguments(parser)
        if name == "next":
            scope.add_argument("--all", action="store_true", help="use all monitored projects")
        return parser

    inventory = add("file-coverage", "summarize a local pinned diff offline")
    inventory.add_argument("base")
    inventory.add_argument("head")
    inventory.add_argument("--reports-stdin", action="store_true", help="read JSON file reports")
    scan = add("scan", "list opened non-draft MRs and review decisions")
    scan.add_argument("--summary", action="store_true", help="omit discussions from the inventory")
    take = add("next", "claim the first available MR and return its context")
    take.add_argument("--skip-iid", type=int, action="append", default=[],
                      help="skip an MR for this walk only (repeatable)")
    take.add_argument("--cursor", help="resume this poll using the cursor from next --all")
    for parser in (scan, take):
        parser.add_argument("--review-existing", action="store_true", help="include baseline MRs")
        parser.add_argument("--include-own", action="store_true", help="also review your own MRs")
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
    retry = add("retry", "reset MR interruption budgets and queue outstanding checks")
    retry.add_argument("iid", type=int)
    repeat = add("repeat", "review changes since the last completed version")
    repeat.add_argument("iid", type=int)
    repeat.add_argument("version", help="version.id from the current snapshot")
    repeat.add_argument("--token", help="switch this chat's active claim to incremental review")
    for parser in (start, repeat, take):
        parser.add_argument("--worker", help="review owner label")
    promote = add("promote-full", "expand an incremental review to the full MR")
    promote.add_argument("iid", type=int)
    promote.add_argument("--token", required=True)
    tasks = add("tasks", "prepare private assignments for the ready reviewer round")
    tasks.add_argument("iid", type=int)
    tasks.add_argument("--token", required=True)
    mode = tasks.add_mutually_exclusive_group()
    mode.add_argument("--input-stdin", action="store_true", help="read task inputs as JSON")
    mode.add_argument("--run", metavar="ATTEMPT", help="run an assigned CLI reviewer")
    for name in ("plan-passes", "record-pass"):
        passes = add(name, "record reviewer assignments or a returned result")
        passes.add_argument("iid", type=int)
        passes.add_argument("--token", required=True)
        if name == "plan-passes":
            passes.add_argument("scope", choices=("standard", "kernel", "empty"))
            passes.add_argument(
                "--extra-reviewer", action="append", default=[], metavar="ROLE=MODEL",
                help="add an independent native model or kimi (repeatable)",
            )
        else:
            passes.add_argument("attempt")
            passes.add_argument("agent", help="returned subagent UUID or full agent path")
            passes.add_argument(
                "--model", action="append", help="verified reviewer model ID (repeatable)"
            )
    triage = add("triage", "prepare independent review of outstanding observations")
    triage.add_argument("iid", type=int)
    triage.add_argument("--token", required=True)
    triage.add_argument("--input-stdin", action="store_true", help="pin the review brief as JSON")
    record = add("record-triage", "accept a completed independent assessment")
    record.add_argument("iid", type=int)
    record.add_argument("attempt")
    record.add_argument("agent")
    record.add_argument("--token", required=True)
    decide = add("decide", "keep a confirmed defect private or link an existing discussion")
    decide.add_argument("iid", type=int)
    decide.add_argument("--token", required=True)
    interrupt = add("interrupt", "record an issued reviewer that stopped without a report")
    interrupt.add_argument("iid", type=int)
    interrupt.add_argument("attempt")
    interrupt.add_argument("--token", required=True)
    release = add("release", "release an unfinished review")
    release.add_argument("iid", type=int)
    release.add_argument("token")
    complete = add("complete", "record a completed review of the current diff")
    complete.add_argument("iid", type=int)
    complete.add_argument("version", help="version.id from the reviewed snapshot")
    complete.add_argument("--token", required=True, help="this chat's review claim")
    complete.add_argument("--notify-unverified", action="store_true",
                          help="reply to unverified open threads when replies are authorized")
    complete.add_argument("--keep-open", action="append", default=[], metavar="THREAD",
                          help="keep a fixed or withdrawn thread open (repeatable)")
    complete.add_argument(
        "--threads-at",
        required=True,
        help="acknowledge inspected threads and publish a status note when clear",
    )
    add("format-finding", "render a finding offline in the project language",
        display=lambda result: print(result["body"]))
    preview = add("preview-thread", "render an anchored draft without posting")
    preview.add_argument("iid", type=int)
    preview.add_argument("diff_id", help="diff.id from the request snapshot")
    confirm = add("confirm", "verify a candidate and save the exact public draft from stdin")
    confirm.add_argument("iid", type=int)
    confirm.add_argument("candidate")
    confirm.add_argument("--token", required=True)
    confirm.add_argument("--discussion-at", required=True)
    confirm.add_argument("--reason", required=True)
    publish = add("publish-ready", "deliver a confirmed finding or post the report after a batch")
    publish.add_argument("iid", type=int)
    publish.add_argument("--token", required=True)
    publish.add_argument("--retry", metavar="MARKER", help="retry a verified unsent intent")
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


def dispatch(args):
    if getattr(args, "all", False):
        registry = project_registry.load()
        return mr_queues.walk(
            registry, cursor=args.cursor, worker=args.worker,
            include_own=args.include_own, review_existing=args.review_existing,
        )

    repo = selection.checkout(args)
    if args.command == "format-finding":
        project = projects.select(repo, capability="review")
        return dict(body=review_messages(project).format_finding(json.load(sys.stdin)))
    if args.command == "file-coverage":
        reports = json.load(sys.stdin) if args.reports_stdin else []
        if not isinstance(reports, list):
            raise CheckError("expected a list of file reports")
        paths = mr_passes.changed_paths(repo, args.base, args.head)
        return mr_passes.file_coverage(paths, reports)

    project, api = open_forge(repo, "review")
    if args.command == "preview-thread":
        return render_thread(api, review_messages(project), args.iid, args.diff_id,
                             json.load(sys.stdin))
    # Resolve the local policy before taking a claim.
    snapshot = args.command in {"start", "next", "repeat", "show"}
    context = project.review_context() if snapshot else None
    if args.command == "show" and args.token is None:
        try:
            context["reviewer"] = mr_tasks.reviewer_options()
        except (CheckError, OSError, ValueError) as exc:
            context["reviewer_error"] = str(exc)
    project_registry.verify_owner(project.name, repo)
    with mr_journal.writer(project.name) as db:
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
                                         cache=Inventory(review.api.repo, project),
                                         skip_iids=set(args.skip_iid))
    if args.command == "start":
        return review.start(args.iid, args.version, again=args.again, worker=args.worker)
    if args.command == "show":
        return review.show(args.iid, args.token)
    if args.command == "retry":
        return review.retry(args.iid)
    if args.command == "repeat":
        return review.claim(args.iid, args.version, repeat=True, token=args.token,
                             worker=args.worker)
    if args.command == "promote-full":
        return review.promote_full(args.iid, args.token)
    if args.command == "plan-passes":
        return review.review_passes(args.iid, args.token, scope=args.scope,
                                    extras=args.extra_reviewer)
    if args.command == "tasks":
        if args.run:
            return mr_tasks.run_external(review, args.iid, args.token, args.run)
        options = json.load(sys.stdin) if args.input_stdin else {}
        return mr_tasks.prepare(review, args.iid, args.token, project, options)
    if args.command == "record-pass":
        report = mr_passes.report_fields(json.load(sys.stdin))
        usage = reviewer_evidence(args.agent)
        model = usage.get("model")
        return review.review_passes(
            args.iid,
            args.token,
            attempt=args.attempt,
            agent=args.agent,
            models=[model] if model else args.model,
            usage=usage,
            **report,
        )
    if args.command == "triage":
        options = json.load(sys.stdin) if args.input_stdin else {}
        return mr_triage.prepare(review, args.iid, args.token, project, options)
    if args.command == "record-triage":
        return mr_triage.record(review, args.iid, args.token, args.attempt, args.agent)
    if args.command == "decide":
        return review.decide(args.iid, args.token, json.load(sys.stdin))
    if args.command == "interrupt":
        return review.interrupt(args.iid, args.token, args.attempt)
    if args.command == "release":
        return review.release(args.iid, args.token)
    if args.command == "complete":
        return review.complete(
            args.iid, args.version, args.token, args.threads_at, keep_open=args.keep_open,
            notify_unverified=args.notify_unverified,
        )
    if args.command == "confirm":
        return review_publication.confirm(
            review, args.iid, args.token, args.discussion_at, args.candidate,
            args.reason, json.load(sys.stdin),
        )
    if args.command == "publish-ready":
        return review_publication.publish_ready(review, args.iid, args.token, args.retry)
    if args.command == "reply":
        return review.update_thread(
            args.iid, args.token, args.discussion, sys.stdin.read(),
            model=reviewer_model() or args.model, seen_at=args.seen_at,
        )
    if args.command == "thread-verdict":
        return review.update_thread(args.iid, args.token, args.discussion,
                                     verdict=json.load(sys.stdin), seen_at=args.seen_at)
    if args.command == "resolve":
        return review.update_thread(args.iid, args.token, args.discussion)
    if args.command == "discard-publication":
        return review_publication.discard(review, args.iid, args.token, args.marker)
    raise CheckError(f"unknown review action: {args.command}")
