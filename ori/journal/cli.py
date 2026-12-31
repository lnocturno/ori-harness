"""Manage findings in the local project journal."""

import json
import re
import sys
from contextlib import nullcontext
from pathlib import Path

from ori.common.cli import command
from ori.common.git import git
from ori.common.task_tree import require
from ori.journal import database, stats
from ori.journal import query as queries
from ori.journal import store as journal
from ori.project import registry
from ori.project import sources as projects

SOURCES = ("audit", "review", "manual", "mr")
PAGE_SIZES = {"list": 20, "search": 20, "show": 5}


def window(args):
    size = PAGE_SIZES[args.action] if args.limit is None else args.limit
    number = 1 if args.page is None else args.page
    require(number > 0, "page numbers start at 1")
    require(size > 0, "expected a positive page size")
    require(number * size < 2**63, "page exceeds SQLite limits")
    return (number - 1) * size, size


def filters(parser):
    parser.add_argument("--priority", choices=(*journal.PRIORITIES, "all"))
    parser.add_argument(
        "--assessment",
        choices=(*journal.ASSESSMENTS, "all"),
        help="show observations with this verdict instead of open findings",
    )
    parser.add_argument("--run", help="only discoveries originating in this audit")


def add_commands(group):
    from ori.investigation import cli, triage
    from ori.journal import repair

    group.add_argument("--assignment", dest="journal_assignment", type=Path,
                       help="use the assigned private journal")
    actions = group.add_subparsers(dest="action", required=True)

    cli.commands(actions.add_parser("triage", help=triage.__doc__), "triage")
    cli.commands(actions.add_parser("fix", help=repair.__doc__), "fix")

    def action(name, help_text):
        parser = command(actions, name, help_text, run_journal)
        if name in ("status", "stats"):
            parser.set_defaults(view="ori.journal.table." + name)
        elif name in PAGE_SIZES:
            parser.set_defaults(view="ori.journal.table.display")
        else:
            parser.set_defaults(display=print_payload)
        return parser

    for name, help_text in (("status", "Show pending observations and tracked findings"),
                            ("stats", "Summarize investigation outcomes and contributions")):
        sub = action(name, help_text)
        sub.add_argument("--project", help="limit reporting to one local project")
        if name == "stats":
            sub.add_argument("--source", choices=(*SOURCES, "fix"))
            sub.add_argument("--mr", type=int, help="review number in the selected project")

    for name, description in (
        ("list", "List finding titles"),
        ("show", "Show findings and decisions"),
        ("search", "Search paths, titles and descriptions"),
    ):
        sub = action(name, description)
        sub.add_argument("--page", type=int, help="one-based page number")
        sub.add_argument("--limit", type=int, help="items per page")
        if name == "search":
            sub.add_argument("text")
        scope = sub.add_mutually_exclusive_group()
        scope.add_argument("--project")
        scope.add_argument("--all", action="store_true", help="include all projects")
        filters(sub)
        sub.add_argument("--source", choices=SOURCES)
        sub.add_argument("--mr", type=int, help="review observations for a local MR or PR number")
        sub.add_argument("--closed", action="store_true")
        sub.add_argument("--remaining", action="store_true", help="unassessed assignment items")
        sub.add_argument("selectors", nargs="*", help="IDs or relative paths")

    add = action("add", "Record a finding on the registered base with Markdown on stdin")
    add.add_argument("path", nargs="?", help="tracked path relative to the project root")
    add.add_argument("--title")
    add.add_argument("--project")
    add.add_argument("--priority", choices=journal.PRIORITIES)
    add.add_argument("--reason", help="why this finding should be tracked")
    add.add_argument("--base", help="require this exact registered branch SHA")
    add.add_argument("--finding", help="attach evidence to this open finding")
    for field in ("cause", "trigger", "effect", "evidence"):
        add.add_argument("--" + field)
    add.add_argument("--mr", metavar="URL", help="source merge or pull request URL")
    add.add_argument("--autofix", action="store_true",
                     help="require current autofix selection for an MR deferral")
    add.add_argument("--thread", help="forge discussion ID")
    add.add_argument("--head", help="reviewed MR or PR commit SHA")

    verdict = action("verdict", "Save one assigned discussion verdict from JSON on stdin")
    verdict.add_argument("thread", help="assigned discussion ID")

    assess = action("assess", "Record an assessment and its rationale")
    assess.add_argument("id", help="observation ID or - for a batch inside a triage assignment")
    assess.add_argument("assessment", nargs="?", choices=journal.ASSESSMENTS)
    assess.add_argument("--priority", choices=journal.PRIORITIES,
                        help="also accept the confirmed observation for tracking")
    assess.add_argument("--reason")
    assess.add_argument("--duplicate-of", help="original observation ID")
    assess.add_argument("--finding", help="confirm against an existing open finding")
    assess.add_argument("--evidence")
    assess.add_argument("--attribution")
    assess.add_argument("--discussion", help="existing discussion covering a review observation")
    close = action("close", "Record why a finding is resolved")
    close.add_argument("id")
    close.add_argument("--reason", required=True)
    reopen = action("reopen", "Restore a closed finding")
    reopen.add_argument("id")
    reopen.add_argument("--reason", default="Reopened manually")
    for sub in (assess, close, reopen):
        sub.add_argument("--project", help="require this project to own the finding")


def observation(args, body):
    require(args.path and args.title, "expected PATH and --title")
    fields = {k: getattr(args, k) for k in ("cause", "trigger", "effect", "evidence")
              if getattr(args, k) is not None}
    return dict(path=args.path, title=args.title, description=body, **fields)


def project_scope(cwd, requested, selectors=(), repos=None):
    require(requested is None or journal.text(requested), "empty project name")
    if requested or (selectors and all(journal.QUALIFIED.fullmatch(v) for v in selectors)):
        return requested
    project = projects.discover(cwd, projects.registry() if repos is None else repos)
    require(project, "specify --project or run inside a registered project")
    registry.verify_owner(project, cwd)
    return project


def query(cwd, args):
    require(not args.remaining, "--remaining requires a triage assignment")
    project = args.project
    if not (args.all or args.run):
        project = project_scope(cwd, project, args.selectors)
    if args.mr is not None:
        require(project and args.mr > 0 and not args.run and args.source in (None, "review"),
                "--mr requires a positive request number in one project and source review")
    if args.action == "search":
        require(journal.text(args.text), "expected search text")
    bounds = window(args) if args.page is not None or args.limit is not None else None
    result = queries.select(
        args.selectors, project=project, closed=args.closed, assessment=args.assessment,
        priority=args.priority, run=args.run, origin=args.source, mr=args.mr,
        search=getattr(args, "text", None),
        titles_only=args.action != "show", window=bounds,
        qualify=args.all or (not project and not args.run),
    )
    if bounds:
        total, items = result
        start, size = bounds
        return dict(total=total, items=items,
                    next_page=start // size + 2 if start + size < total else None)
    return dict(total=len(result), items=result, next_page=None)


def add(cwd, args):
    repos = projects.registry()
    project = project_scope(cwd, args.project, repos=repos)
    require(not args.autofix or args.mr, "--autofix requires --mr")
    mr = None
    if any(v is not None for v in (args.mr, args.thread, args.head)):
        require(all(journal.text(v) for v in
                    (args.mr, args.thread, args.head, args.base, args.reason)),
                "MR findings require --mr, --thread, --head, --base and --reason")
        require(re.fullmatch(r"https?://[^\s?#]+/(?:pull|merge_requests)/[1-9]\d*/?", args.mr),
                "expected a merge or pull request URL")
        require(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", args.head),
                "expected a full reviewed commit SHA")
        mr = dict(mr=args.mr.rstrip("/"), thread=args.thread.strip(), head=args.head)
    item = observation(args, sys.stdin.read())
    base = projects.pin(repos, project)["base"]
    require(args.base is None or base == args.base, f"registered base is now {base}")
    repo = projects.repository(repos, project)
    require(journal.text(args.path) and not {"", ".", ".."}.intersection(args.path.split("/")),
            "expected a tracked finding path")
    tree = git(repo, "--no-lazy-fetch", "--literal-pathspecs", "ls-tree", "-z", "--full-tree",
               base, "--", args.path).stdout
    mode, _, path = tree.removesuffix("\0").partition("\t")
    journal.validate_observation(item, [path] if " blob " in mode else [])
    reason = "Manual entry" if args.reason is None else args.reason
    with registry.writable() as db:
        registry.check_owner(db, project, repo, base, claim=True)
    finding = journal.local(project, args.finding)[1] if args.finding else None
    guard = nullcontext()
    if mr:
        from ori.mr.fix import deferral_guard

        guard = deferral_guard(project, repo, mr, autofix=args.autofix)
    with guard:
        return journal.add(project, base, item, args.priority or "normal", reason,
                           mr=mr, finding=finding)


def dispatch(cwd, args):
    if args.action == "status":
        return stats.status(args.project)
    if args.action == "stats":
        return stats.run(args.project, args.source, args.mr)
    if args.action == "add":
        return add(cwd, args)
    if args.action in PAGE_SIZES:
        return query(cwd, args)
    scope = project_scope(cwd, args.project, [args.id])
    project, key = journal.local(scope, args.id)
    with database.connect(project, write=True) as db:
        if args.action == "assess":
            require(args.discussion is None, "--discussion requires a review assessment")
            linked = {k: journal.local(project, getattr(args, k))[1]
                      for k in ("finding", "duplicate_of") if getattr(args, k)}
            result = journal.assess(db, key, args.assessment, args.reason, priority=args.priority,
                                    evidence=args.evidence, attribution=args.attribution, **linked)
        else:
            result = journal.transition(db, key, args.action, args.reason)
    return dict(project=project, **result)


def print_payload(result):
    print(json.dumps(result, ensure_ascii=False))


def run_journal(args):
    if args.journal_assignment is not None:
        require(args.action not in ("status", "stats"), "reports require a project journal")
        require(not getattr(args, "autofix", False), "--autofix requires a project journal")
        from ori.investigation import commands

        args.display = print_payload
        return dict(status="PASS", **commands.dispatch(args))
    require(args.action != "verdict", "verdict requires a review assignment")
    cwd = Path.cwd()
    require_coordinator(cwd)
    return dict(status="PASS", **dispatch(cwd, args))


def require_coordinator(cwd):
    if any(p.name == "work" and (p.parent / "job.json").is_file()
           for p in (cwd, *cwd.parents)):
        raise ValueError("use --assignment in a managed workspace")
