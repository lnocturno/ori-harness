"""Project the dispatch ledger onto individual requests without opening a writer."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager

from ori.agents.codex import runs, threads
from ori.mr.dispatcher import author, jobs, store
from ori.mr.review.tasks import ROLES


@contextmanager
def reader():
    path = store.path()
    if not path.exists():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def last_round(db):
    if db is not None:
        row = db.execute("""
            SELECT id, created, json_extract(coalesce(report,snapshot),'$.status') AS status
            FROM rounds ORDER BY id DESC LIMIT 1
        """).fetchone()
        if row:
            return dict(row)


def active_autofixes(db, scope):
    """Project completed author stacks between polls without releasing reservations."""
    if db is None:
        return
    for row in store.active(db):
        job = store.task(row)
        if job.scope != scope or job.kind != "autofix":
            continue
        if (row["thread"] and not author.interruption(author.outcomes(db, row["id"]))
                and runs.observed(row["thread"])):
            continue
        yield job


def targets(job):
    if job.kind == "review":
        yield job.iid, job.version, job.head, None
    else:
        yield from job.targets


def review_outcome(row, receipt, report):
    """A receipt decides success. Only terminal evidence identifies a stopped reviewer."""
    if receipt:
        detail = receipt.get("retry_reason")
        return dict(ended=receipt.get("completed_at"), detail=detail,
                    result="interrupted" if detail else "completed",
                    reason="missing_thread" if detail else None)

    reason = row["reason"]
    turns = json.loads(row["turns"]) if row["turns"] else []
    if not row["ended"] and row["thread"]:
        terminal = runs.observed(row["thread"])
        if terminal:
            outcome, results = terminal
            turns = jobs.review_turns(results)
            reason = jobs.interruption(reason, outcome)
            if not reason:
                reason = "missing_receipt" if row["started"] else "not_started"
        elif row["started"] and (live := runs.running_children(row["thread"])):
            # A coordinator can report an interruption before its reviewers finish.
            roles = [t["role"] for t in jobs.review_turns(live) if t["role"] in ROLES]
            return dict(result="running", reason=reason, ended=None, running_roles=roles)
    if not reason:
        result = "completed" if row["ended"] else ("running" if row["started"] else "starting")
        return dict(result=result, reason=None, ended=None)

    ended = max((turn.get("ended", 0) for turn in turns), default=0) or report.get("reported")
    if reason == "launch_timeout":
        ended = row["created"] + jobs.START_TIMEOUT
    outcomes = {t["role"]: t["outcome"] for t in turns if t["role"] in ROLES}
    detail = report.get("detail")
    if reason not in jobs.REASONS:
        reason, detail = "interrupted", reason
    return dict(result="interrupted", reason=reason, detail=detail, ended=ended,
                role_outcomes=outcomes)


def project(db, journal, kind):
    """Expand stack attempts using each member's pin, including pre-start failures."""
    waiting, history = {}, defaultdict(list)
    if db is None:
        return waiting, history
    params = journal.scope, kind
    for row in db.execute("""
        SELECT t.spec,r.created FROM tasks t LEFT JOIN rounds r ON r.id=t.queued
        WHERE t.scope=? AND t.kind=? AND t.visible AND t.state='PENDING'
    """, params):
        job = store.task(row)
        for iid, version, _, _ in targets(job):
            waiting[iid, version] = dict(since=row["created"])

    reports = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt_reports'").fetchone():
        reports = {r["attempt"]: dict(r) for r in db.execute("""
            SELECT r.* FROM attempt_reports r JOIN attempts a ON a.id=r.attempt
            JOIN tasks t ON t.id=a.task WHERE t.scope=? AND t.kind=?
        """, params)}
    counts = Counter()
    for row in db.execute("""
        SELECT a.*,w.iid,w.pin,w.result,w.sha,w.reason AS member_reason,r.turns
        FROM tasks t JOIN attempts a ON t.id=a.task LEFT JOIN author_work w ON a.id=w.job
        LEFT JOIN review_runs r ON r.attempt=a.id
        WHERE t.scope=? AND t.kind=? ORDER BY a.id
    """, params):
        job = store.task(row)
        pin = json.loads(row["pin"]) if row["pin"] else None
        if pin:
            if not pin.get("fix_snapshot"):
                continue
            members = [(row["iid"], pin["version"]["id"], pin["version"]["head"], pin["parent"])]
        else:
            members = targets(job)
        for iid, version, head, parent in members:
            counts[iid, version] += 1
            attempt = dict(id=row["id"], number=counts[iid, version], version=version, head=head,
                           created=row["created"], started=row["started"], reconciled=row["ended"])
            report = reports.get(row["id"], {})
            if kind == "review":
                receipt = journal.receipt(iid, version, jobs.label(row["id"], row["thread"]))
                attempt.update(review_outcome(row, receipt, report))
            else:
                reason, result, ended = row["reason"], row["result"], row["ended"]
                if result:
                    ended = pin.get("recorded_at") or ended
                    reason = row["member_reason"]
                elif reason:
                    result = "interrupted"
                else:
                    result = "running" if row["started"] else "starting"
                attempt.update(key=job.key, parent=parent, sha=row["sha"], ended=ended,
                               chat_url=threads.url(row["thread"]), result=result,
                               reason=reason, detail=report.get("detail"))
            history[iid].append(attempt)
    return waiting, history


def current(history, version):
    """Only credit publication across revisions when the observed head is its output."""
    if not version:
        return []
    return [a for a in history if a["version"] == version["id"] or (
        a["result"] == "published" and a["sha"] == version["head"]
    )]


def unobserved_publication(history, version, observed_at):
    """The forge listing may still describe the input of a confirmed push."""
    if not history or not version or observed_at is None:
        return None
    last = history[-1]
    if (last["result"] == "published" and last["head"] == version["head"]
            and last["sha"] != version["head"] and last["ended"] is not None
            and int(observed_at) <= last["ended"]):
        return last["sha"]


def failure(attempts):
    for attempt in reversed(attempts):
        if attempt["result"] in ("interrupted", "running") and attempt.get("reason"):
            return attempt["reason"]
        if attempt["result"] not in ("running", "starting"):
            break


def autofix(row, waiting, history, work):
    version = row["version"]
    current_jobs = current(history[row["iid"]], version)
    # While the previous author still owns the stack, show its result
    # instead of the prospective fix that would follow the blocked review.
    if row.get("published_head"):
        current_jobs = history[row["iid"]][-1:]
        work = None
    elif work and work.deferred and row["review"]["stage"] == "autofix":
        work = None
    # A new stack can share the previous head without sharing its findings.
    # Keep live workers and unpublished commits visible across input changes.
    if work:
        current_jobs = [a for a in current_jobs if a["key"] == work.job.key
                        or a["result"] in ("running", "starting", "prepared")]
    latest = current_jobs[-1] if current_jobs else {}
    result = latest.get("result")
    due = work and work.due
    reason = latest.get("reason")
    parent = latest.get("parent")
    since = latest.get("ended")
    if row["draft"] or not version:
        state, since = "idle", None
    elif result in ("running", "starting"):
        state = result
        since = latest["started"] or latest["created"]
        if parent:
            previous = next((a for a in reversed(history[parent])
                             if a["id"] == latest["id"]), None)
            if previous and previous["result"] not in ("published", "no_changes"):
                state = "wait_parent"
            elif previous and previous["ended"]:
                since = previous["ended"]
    elif result == "interrupted":
        state = "retry" if due or not latest["reconciled"] else "interrupted"
    elif due and result != "prepared":
        queued = waiting.get((row["iid"], version["id"])) if work.state == "PENDING" else None
        since = queued["since"] if queued else None
        parent = next(parent for iid, _, _, parent in work.job.targets if iid == row["iid"])
        reason = None
        state = "wait_review" if work.deferred or row["review"]["state"] == "running" else "pending"
    else:
        state = result or "idle"
    return dict(state=state, since=since, reason=reason, parent=parent,
                attempts=len(current_jobs), last_error=failure(current_jobs),
                chat_url=latest.get("chat_url"), sha=latest.get("sha"))
