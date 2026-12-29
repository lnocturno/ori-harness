"""Manage findings in the local project journal."""

import json
import re
import sys
from pathlib import Path

from ori.common.cli import command
from ori.common.git import git
from ori.common.task_tree import require
from ori.journal import store as journal
from ori.project import registry
from ori.project import sources as projects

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
        help="default: accepted for open findings, all for closed findings",
    )
    parser.add_argument("--run", help="only discoveries originating in this audit")


def add_commands(group):
    actions = group.add_subparsers(dest="action", required=True)

    review = actions.add_parser("review", help="use a private MR reviewer assignment")
    review.add_argument("--assignment-file", required=True, type=Path)
    operations = review.add_subparsers(dest="operation", required=True)
    for name, description in (
        ("list", "List observations and discussions in this assignment"),
        ("search", "Search observations and discussions"),
        ("show", "Read one R- observation or T- discussion"),
        ("add", "Record one private observation from JSON on stdin"),
    ):
        parser = command(operations, name, description, run_review)
        parser.set_defaults(display=print_payload)
        if name in ("search", "show"):
            parser.add_argument("selector", metavar="TEXT" if name == "search" else "ID")

    def action(name, help_text):
        parser = command(actions, name, help_text, run_journal)
        if name in {"list", "show"}:
            parser.set_defaults(view="ori.journal.table.display")
        else:
            parser.set_defaults(display=print_payload)
        return parser

    for name, description in (
        ("list", "List finding titles"),
        ("show", "Show findings and decisions"),
        ("search", "Search the auditor's snapshot"),
    ):
        sub = action(name, description)
        sub.add_argument("--page", type=int, help="one-based page number")
        sub.add_argument("--limit", type=int, help="items per page")
        if name == "search":
            sub.add_argument("text")
            continue
        scope = sub.add_mutually_exclusive_group()
        scope.add_argument("--project")
        scope.add_argument("--all", action="store_true", help="include all projects")
        filters(sub)
        sub.add_argument("--source", choices=("audit", "manual", "mr"))
        sub.add_argument("--closed", action="store_true")
        sub.add_argument("--remaining", action="store_true", help="unassessed assignment items")
        sub.add_argument("selectors", nargs="*", help="IDs or relative paths")

    add = action("add", "Record a finding on the registered base with Markdown on stdin")
    add.add_argument("path", help="tracked path relative to the project root")
    add.add_argument("--title", required=True)
    add.add_argument("--project")
    add.add_argument("--priority", choices=journal.PRIORITIES)
    add.add_argument("--reason", help="why this finding should be tracked")
    add.add_argument("--base", help="require this exact registered branch SHA")
    add.add_argument("--mr", metavar="URL", help="source merge or pull request URL")
    add.add_argument("--thread", help="forge discussion ID")
    add.add_argument("--head", help="reviewed MR or PR commit SHA")

    assess = action("assess", "Record an assessment and its rationale")
    assess.add_argument("id", help="finding ID or - for a batch inside a triage assignment")
    assess.add_argument("assessment", nargs="?", choices=journal.ASSESSMENTS)
    assess.add_argument("--priority", choices=journal.PRIORITIES)
    assess.add_argument("--reason")
    close = action("close", "Record why a finding is resolved")
    close.add_argument("id")
    close.add_argument("--reason", required=True)
    reopen = action("reopen", "Restore a closed finding")
    reopen.add_argument("id")
    for sub in (assess, close, reopen):
        sub.add_argument("--project", help="require this project to own the finding")


def query(cwd, args):
    require(not args.remaining, "--remaining requires a triage assignment")
    by_id = args.selectors and all(isinstance(journal.selector(s), int) for s in args.selectors)
    project = args.project
    if not (project or args.all or args.run or by_id):
        project = projects.discover(cwd, projects.registry())
    bounds = window(args) if args.page is not None or args.limit is not None else None
    result = journal.select(
        journal.directory(), args.selectors, project=project, closed=args.closed,
        assessment=args.assessment, priority=args.priority, run=args.run, origin=args.source,
        titles_only=args.action == "list", window=bounds,
    )
    if bounds:
        total, items = result
        start, size = bounds
        return dict(total=total, items=items,
                    next_page=start // size + 2 if start + size < total else None)
    return dict(total=len(result), items=result, next_page=None)


def add(cwd, args):
    repos = projects.registry()
    project = projects.discover(cwd, repos, args.project)
    require(project, "specify --project or run inside a registered project")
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
    item = dict(path=args.path, title=args.title, description=sys.stdin.read())
    base = projects.pin(repos, project)["base"]
    require(args.base is None or base == args.base, f"registered base is now {base}")
    repo = projects.repository(repos, project)
    require(journal.text(args.path) and not {"", ".", ".."}.intersection(args.path.split("/")),
            "expected a tracked finding path")
    tree = git(repo, "--no-lazy-fetch", "--literal-pathspecs", "ls-tree", "-z", "--full-tree",
               base, "--", args.path).stdout
    mode, _, path = tree.removesuffix("\0").partition("\t")
    journal.validate_finding(item, [path] if " blob " in mode else [])
    reason = "Manual entry" if args.reason is None else args.reason
    with registry.writable() as db:
        registry.check_owner(db, project, repo, base, claim=True)
    return journal.add(journal.directory(), project, base, item, args.priority or "normal",
                       reason, mr=mr)


def dispatch(cwd, args):
    if args.action == "add":
        return add(cwd, args)
    require(args.action != "search", "search requires an audit assignment")
    if args.action in ("list", "show"):
        return query(cwd, args)
    require(re.fullmatch(r"F-[0-9]+", args.id), "expected a finding ID")
    if args.action == "reopen":
        return journal.reopen(journal.directory(), args.id, project=args.project)
    return journal.decide(journal.directory(), args.id,
                          args.assessment if args.action == "assess" else "close",
                          args.reason, priority=getattr(args, "priority", None),
                          project=args.project)


def print_payload(result):
    print(json.dumps(result, ensure_ascii=False))


def run_journal(args):
    cwd = Path.cwd()
    for path in (cwd, *cwd.parents):
        if path.name == "work" and (path.parent / "job.json").is_file():
            from ori.audit import commands

            args.display = print_payload
            return dict(status="PASS", **commands.dispatch(path.parent, args))
    return dict(status="PASS", **dispatch(cwd, args))


def run_review(args):
    from ori.mr.review.journal import request

    finding = json.load(sys.stdin) if args.operation == "add" else None
    result = request(args.assignment_file, args.operation, getattr(args, "selector", ""), finding)
    if args.operation in ("list", "search"):
        return dict(status="PASS", items=result)
    return dict(status="PASS", **result)
