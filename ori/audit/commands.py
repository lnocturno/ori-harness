"""Restrict journal access to the active assignment and stage private decisions."""

import json
import sys
import uuid
from pathlib import Path

from ori.common.task_tree import require
from ori.journal import query
from ori.journal import store as journal
from ori.journal.cli import PAGE_SIZES, observation, window

from . import selection


def selection_prompt(plan):
    if len(plan["versions"]) <= PAGE_SIZES["show"]:
        return "Read the selected findings with ori journal show."
    return (
        "Cover every selected finding. Use ori journal list for titles and "
        "ori journal show [ID ...] for details. Follow next_page with --page N."
    )


def stage(folder, key, item):
    # The executor only writes to its own checkpoint directory, even under bubblewrap.
    path = folder / "observations" / (key + ".json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(item, ensure_ascii=False))
    tmp.replace(path)
    return dict(saved=key)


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
                and journal.ID.fullmatch(row["id"]) and row["id"].startswith("O-") for row in rows
            ),
            f"invalid audit index in {path}",
        )
        entries.update((row["id"], row) for row in rows)
    return list(entries.values())


def read_assignment(folder, args, auditor, settings):
    project = settings["journal_project"]
    snapshot = Path(settings["journal_path"])
    require(
        not any((args.all, args.closed, args.assessment, args.run, args.priority, args.source)),
        "selection already pinned",
    )
    if args.action == "search":
        require(auditor, "search is for auditors")
        require(journal.text(args.text), "expected search text")
        rows = query.filter_items(audit_index(folder), args.selectors, allow_empty=True)
        return page(query.snapshot_details(project, rows, snapshot, args.text.casefold()), args)
    if auditor:
        rows = audit_index(folder)
        if args.action == "show":
            require(
                args.selectors
                and all(journal.ID.fullmatch(v) for v in args.selectors),
                "specify observation IDs",
            )
    else:
        total, items = selection.page(folder, args.selectors, args.remaining, *window(args))
        return page(items, args, total=total)
    items = query.filter_items(
        rows, args.selectors, allow_empty=auditor and args.action == "list"
    )
    result = page(items, args)
    if auditor and args.action == "show":
        result["items"] = query.snapshot_details(project, result["items"], snapshot)
    return result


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


def dispatch(folder, args):
    require(not getattr(args, "project", None), "selection already pinned")
    require(args.action != "reopen", "cannot reopen in an assignment")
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
        require(not args.finding, "finding links require a direct decision")
        if args.id == "-":
            require(
                all(v is None for v in (args.assessment, args.reason, args.priority,
                                        args.duplicate_of, args.attribution, args.evidence)),
                "use assess - alone",
            )
            rows = [decision(line.rstrip("\r\n")) for line in sys.stdin if line.strip()]
        else:
            rows = [(args.id, args.assessment, args.priority, args.reason,
                     args.duplicate_of, args.attribution, args.evidence)]
        return selection.assess(folder, rows, job["history"][-1]["id"])
    if args.action in PAGE_SIZES:
        return read_assignment(folder, args, auditor, settings)
    if args.action == "close":
        require(settings.get("git_series"), "only repair editors may close findings")
        with selection.connect(folder) as db:
            found = db.execute("SELECT 1 FROM items WHERE id=?", (args.id,)).fetchone()
        require(found, "ID outside this assignment")
        require(journal.text(args.reason), "explain resolution on the unedited base")
        attempt = job["history"][-1]["id"]
        return stage(folder, args.id, dict(id=args.id, reason=args.reason, attempt=attempt))
    require(auditor, "only auditors can add findings")
    require(not any(v is not None for v in (
        args.priority, args.reason, args.mr, args.head, args.thread, args.base, args.finding
    )), "auditors can only report pending observations")
    item = observation(args)
    prefix = settings["edit_root"] + "/" if "edit_root" in settings else ""
    files = json.loads((folder / "before.json").read_bytes())
    paths = {p.removeprefix(prefix) for p in files if p.startswith(prefix)}
    journal.validate_observation(item, paths)
    return stage(folder, uuid.uuid4().hex, item)
