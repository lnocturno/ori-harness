"""Restrict journal access to the active assignment and stage private decisions."""

import json
import sys
import uuid

from ori.common.task_tree import require
from ori.journal import query, series
from ori.journal import store as journal
from ori.journal.cli import PAGE_SIZES, observation, window

from . import journal as private
from . import selection


def selection_prompt(plan):
    if len(plan["versions"]) <= PAGE_SIZES["show"]:
        return "Read the selected findings with ori journal show."
    return (
        "Cover every selected finding. Use ori journal list for titles and "
        "ori journal show [ID ...] for details. Follow next_page with --page N."
    )


def page(rows, args, *, total=None):
    start, size = window(args)
    if total is None:
        total = len(rows)
        rows = rows[start:start + size]
    if args.action != "show":
        roots = [s.rstrip("/") for s in args.selectors if not journal.ID.fullmatch(s)]
        if roots:
            for row in rows:
                for report in row.get("observations", ()):
                    if query.under(report["path"], roots):
                        row.update(path=report["path"], title=report["title"])
                        break
        keys = ("id", "project", "path", "title", "priority")
        rows = [{k: row[k] for k in keys if k in row} for row in rows]
    next_page = start // size + 2 if start + size < total else None
    return dict(total=total, next_page=next_page, items=rows)


def read_assignment(folder, args, auditor):
    if not auditor:
        require(args.action != "search", "search is for auditors and reviewers")
        total, items = selection.page(folder, args.selectors, args.remaining, *window(args))
        return page(items, args, total=total)
    rows = json.loads((folder / "snapshot.json").read_bytes())
    require(
        isinstance(rows, list) and all(
            isinstance(row, dict) and isinstance(row.get("id"), str)
            and journal.ID.fullmatch(row["id"]) and row["id"].startswith("O-")
            and all(journal.text(row.get(k)) for k in ("path", "title", "description"))
            for row in rows
        ),
        "invalid audit snapshot",
    )
    if args.action == "search":
        require(journal.text(args.text), "expected search text")
        text = args.text.casefold()
        rows = [r for r in rows if any(text in r[k].casefold()
                                       for k in ("path", "title", "description"))]
    if args.action == "show":
        require(args.selectors and all(journal.ID.fullmatch(v) for v in args.selectors),
                "specify observation IDs")
    items = query.filter_items(rows, args.selectors, allow_empty=args.action != "show")
    if args.action != "show":
        items = [query.index_entry(row) for row in items]
    return page(items, args)


def decision(line):
    fields = line.split(None, 2)
    require(len(fields) == 3, "expected ID DECISION [PRIORITY] REASON")
    identity, action, reason = fields
    priority = None
    if action == "confirmed":
        parts = reason.split(None, 1)
        require(len(parts) == 2, "expected ID confirmed PRIORITY REASON")
        priority, reason = parts
    return identity, action, priority, reason, None, None, None


def dispatch(args):
    # A slow producer must not hold up the coordinator's final drain.
    needs_input = args.action in ("add", "verdict") or (args.action == "assess" and args.id == "-")
    body = sys.stdin.read() if needs_input else None
    with private.access(args.journal_assignment) as grant:
        return assigned(args.journal_assignment.parent, grant, args, body)


def assigned(folder, grant, args, body):
    role = grant["role"]
    review_assessor = role == "review_assessor"
    require(role in {"auditor", "assessor", "repair", "reviewer"} or review_assessor,
            "unknown journal role")
    require(not getattr(args, "project", None), "selection already pinned")
    require(args.action != "reopen", "cannot reopen in an assignment")
    if args.action in PAGE_SIZES:
        require(not any((args.all, args.closed, args.assessment, args.run,
                         args.priority, args.source, args.mr)), "selection already pinned")
    auditor = role == "auditor"
    if args.action == "assess" or getattr(args, "remaining", False):
        require(role == "assessor" or review_assessor, "only assessors can record decisions")
    if role == "reviewer":
        return review(folder, args, body)
    require(args.action != "verdict", "verdict requires a review assignment")
    if args.action == "assess":
        require(not args.finding, "finding links require a direct decision")
        require(review_assessor or args.discussion is None,
                "--discussion requires a review assessment")
        if args.id == "-":
            require(not review_assessor, "assess review observations individually")
            require(
                all(v is None for v in (args.assessment, args.reason, args.priority,
                                        args.duplicate_of, args.attribution, args.evidence)),
                "use assess - alone",
            )
            rows = [decision(line.rstrip("\r\n")) for line in body.splitlines() if line.strip()]
        else:
            rows = [(args.id, args.assessment, args.priority, args.reason,
                     args.duplicate_of, args.attribution, args.evidence)]
        return selection.assess(folder, rows, grant["attempt"], review=review_assessor,
                                discussion=args.discussion)
    if args.action in PAGE_SIZES:
        return read_assignment(folder, args, auditor)
    if args.action == "close":
        require(role == "repair", "only repair editors may close findings")
        with selection.connect(folder) as db:
            found = db.execute("SELECT 1 FROM items WHERE id=?", (args.id,)).fetchone()
        require(found, "ID outside this assignment")
        require(journal.text(args.reason), "explain resolution on the unedited base")
        series.verify_base(folder / "work" / grant["prefix"], grant["base"])
        return private.stage(folder, args.id, dict(
            id=args.id, reason=args.reason, attempt=grant["attempt"], base=grant["base"],
        ))
    require(auditor, "only auditors can add findings")
    require(not any(v is not None for v in (
        args.priority, args.reason, args.mr, args.head, args.thread, args.base, args.finding
    )), "auditors can only report pending observations")
    item = observation(args, body)
    prefix = grant["prefix"]
    files = json.loads((folder / "before.json").read_bytes())
    paths = {p.removeprefix(prefix) for p in files if p.startswith(prefix)}
    journal.validate_observation(item, paths)
    return private.stage(folder, uuid.uuid4().hex, dict(item, attempt=grant["attempt"]))


def review(folder, args, body):
    from ori.mr.review import workspace

    if args.action == "verdict":
        return workspace.request(folder, "verdict", args.thread, json.loads(body))

    if args.action == "add":
        require(all(getattr(args, k) is None for k in (
            "path", "title", "cause", "trigger", "effect", "evidence", "reason",
            "priority", "mr", "thread", "head", "base", "finding",
        )), "reviewers supply a single JSON observation on stdin")
        return workspace.request(folder, "add", finding=json.loads(body))
    require(args.action in PAGE_SIZES, "reviewers can only read or add observations")
    if args.action == "show":
        require(len(args.selectors) == 1, "specify a single entry ID")
        items = [workspace.request(folder, "show", args.selectors[0])]
    else:
        require(not args.selectors, "use search TEXT to filter the review snapshot")
        items = workspace.request(folder, args.action, getattr(args, "text", ""))
    start, size = window(args)
    return dict(total=len(items), items=items[start:start + size],
                next_page=start // size + 2 if start + size < len(items) else None)
