"""Access the shared journal or the selection in the current assignment."""

import argparse
import json
import re
import sqlite3
import sys
import uuid
from pathlib import Path

from git_ops import CheckError
from task_tree import require

from . import journal, projects, selection

PAGE_SIZES = {"list": 20, "search": 20, "show": 5}


def selection_prompt(plan):
    if len(plan["versions"]) <= PAGE_SIZES["show"]:
        return "Read the selected findings with ori-journal show."
    return (
        "Cover every selected finding. Use ori-journal list for titles and "
        "ori-journal show [ID ...] for details. Follow next_page with --page N."
    )


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("list", "titles"),
        ("show", "full observations"),
        ("search", "find text in the auditor's snapshot"),
    ):
        sub = actions.add_parser(name, help=help_text)
        sub.add_argument("--page", type=int, help="one-based page number")
        sub.add_argument("--limit", type=int, help="items per page")
        if name == "search":
            sub.add_argument("text")
            continue
        sub.add_argument("--project")
        journal.filters(sub)
        sub.add_argument("--closed", action="store_true")
        sub.add_argument("--remaining", action="store_true", help="unassessed assignment items")
        sub.add_argument("selectors", nargs="*", help="IDs or relative paths")
    assess = actions.add_parser("assess", help="save a decision in this triage assignment")
    assess.add_argument("id", help="finding ID or - for ID DECISION [PRIORITY] REASON lines")
    assess.add_argument("assessment", nargs="?", choices=journal.ASSESSMENTS)
    assess.add_argument("--priority", choices=journal.PRIORITIES)
    assess.add_argument("--reason")
    add = actions.add_parser("add", help="save a new audit observation, Markdown on stdin")
    add.add_argument("path", help="tracked path relative to the primary repository")
    add.add_argument("--title", required=True)
    close = actions.add_parser("close", help="already resolved on the unedited repair base")
    close.add_argument("id")
    close.add_argument("--reason", required=True)
    return parser.parse_args(argv)


def assignment():
    cwd = Path.cwd()
    for path in (cwd, *cwd.parents):
        if path.name == "work" and (path.parent / "job.json").is_file():
            return path.parent
    return None


def stage(folder, key, item):
    # The executor only writes to its own checkpoint directory, even under bubblewrap.
    path = folder / "observations" / (key + ".json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(item, ensure_ascii=False))
    tmp.replace(path)
    return dict(saved=key)


def window(args):
    size = PAGE_SIZES[args.action] if args.limit is None else args.limit
    number = 1 if args.page is None else args.page
    require(number > 0, "page numbers start at 1")
    require(size > 0, "expected a positive page size")
    require(number * size < 2**63, "page exceeds SQLite limits")
    return (number - 1) * size, size


def page(rows, args, *, total=None):
    start, size = window(args)
    if total is None:
        total = len(rows)
        rows = rows[start:start + size]
    if args.action != "show":
        keys = ("id", "project", "path", "title", "priority")
        rows = [{k: row[k] for k in keys if k in row} for row in rows]
    next_page = start // size + 2 if start + size < total else None
    return dict(total=total, next_page=next_page, items=rows)


def audit_index(folder):
    """The launch snapshot plus completed rounds from this executor only."""
    entries = {}
    for path in (folder.parent / "known.json", folder / "previous.json"):
        if not path.is_file():
            continue
        rows = json.loads(path.read_bytes())
        require(
            isinstance(rows, list) and all(
                isinstance(row, dict) and isinstance(row.get("id"), str)
                and re.fullmatch(r"F-[0-9]+", row["id"]) for row in rows
            ),
            f"invalid audit index in {path}",
        )
        entries.update((row["id"], row) for row in rows)
    return list(entries.values())


def read_assignment(folder, args, auditor):
    root = folder.parents[2]  # <journal>/runs/<run>/<executor>
    if args.action == "search":
        require(auditor, "search is for auditors")
        require(journal.text(args.text), "expected search text")
        rows = journal.snapshot_details(root, audit_index(folder), args.text.casefold())
        return page(rows, args)
    require(
        not (args.project or args.closed or args.assessment or args.run or args.priority),
        "selection already pinned",
    )
    if auditor:
        rows = audit_index(folder)
        if args.action == "show":
            require(
                args.selectors
                and all(isinstance(journal.selector(v), int) for v in args.selectors),
                "specify finding IDs",
            )
    else:
        total, items = selection.page(folder, args.selectors, args.remaining, *window(args))
        return page(items, args, total=total)
    items = journal.filter_items(
        rows, args.selectors, allow_empty=auditor and args.action == "list"
    )
    result = page(items, args)
    if auditor and args.action == "show":
        result["items"] = journal.snapshot_details(root, result["items"])
    return result


def decision(line):
    fields = line.split(None, 2)
    require(len(fields) == 3, "expected ID DECISION [PRIORITY] REASON")
    identity, action, reason = fields
    priority = None
    if action == "accepted":
        parts = reason.split(None, 1)
        require(len(parts) == 2, "expected ID accepted PRIORITY REASON")
        priority, reason = parts
    return identity, action, priority, reason


def dispatch(args):
    folder = assignment()
    if getattr(args, "remaining", False):
        require(folder is not None, "--remaining requires a triage assignment")
    if folder is not None:
        job = json.loads((folder / "job.json").read_bytes())
        settings = job["settings"]
        require(
            settings.get("observations") or settings.get("triage"),
            "no journal for standalone delegation",
        )
        require(job["status"] in ("running", "waiting"), "assignment is inactive")
        auditor = not (settings.get("git_series") or settings.get("triage"))
        if args.action == "assess" or getattr(args, "remaining", False):
            require(settings.get("triage"), "only assessors can record decisions")
        if args.action == "assess":
            if args.id == "-":
                require(
                    args.assessment is None and args.reason is None and args.priority is None,
                    "use assess - alone",
                )
                rows = [decision(line.rstrip("\r\n")) for line in sys.stdin if line.strip()]
            else:
                rows = [(args.id, args.assessment, args.priority, args.reason)]
            return selection.assess(folder, rows)
        if args.action in PAGE_SIZES:
            return read_assignment(folder, args, auditor)
        if args.action == "close":
            require(settings.get("git_series"), "only repair editors may close findings")
            with selection.connect(folder) as db:
                found = db.execute("SELECT 1 FROM items WHERE id=?", (args.id,)).fetchone()
            require(found, "ID outside this assignment")
            require(journal.text(args.reason), "explain resolution on the unedited base")
            attempt = job["history"][-1]["id"]
            return stage(folder, args.id, dict(id=args.id, reason=args.reason, attempt=attempt))
        require(auditor, "only auditors can add findings")
        item = dict(path=args.path, title=args.title, description=sys.stdin.read())
        prefix = settings["edit_root"] + "/" if "edit_root" in settings else ""
        files = json.loads((folder / "before.json").read_bytes())
        paths = {p.removeprefix(prefix) for p in files if p.startswith(prefix)}
        journal.validate_finding(item, paths)
        return stage(folder, uuid.uuid4().hex, item)

    require(args.action in ("list", "show"), "run this command inside an assigned workspace")
    bounds = window(args) if args.page is not None or args.limit is not None else None
    result = journal.select(
        projects.directory(),
        args.selectors,
        project=args.project,
        closed=args.closed,
        assessment=args.assessment,
        priority=args.priority,
        run=args.run,
        titles_only=args.action == "list",
        window=bounds,
    )
    if bounds:
        total, items = result
        return page(items, args, total=total)
    return result


def main(argv):
    try:
        result = dispatch(options(argv))
        if isinstance(result, dict) and "items" in result:
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (CheckError, OSError, ValueError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
