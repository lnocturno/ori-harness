"""Project the dispatch ledger onto individual requests without opening a writer."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager

from ori.agents.codex import threads
from ori.mr.dispatcher import jobs, store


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


def targets(job):
    if job.kind == "review":
        yield job.iid, job.version, job.head, None
    else:
        yield from job.targets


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
        for iid, version, _, parent in targets(store.task(row)):
            waiting[iid, version] = dict(since=row["created"], parent=parent)

    counts = Counter()
    for row in db.execute("""
        SELECT a.*,w.iid,w.pin,w.result,w.sha,w.reason AS member_reason
        FROM tasks t JOIN attempts a ON t.id=a.task LEFT JOIN author_work w ON a.id=w.job
        WHERE t.scope=? AND t.kind=? ORDER BY a.id
    """, params):
        job = store.task(row)
        pin = json.loads(row["pin"]) if row["pin"] else None
        if pin:
            if not pin["review_started"]:
                continue
            members = [(row["iid"], pin["version"]["id"], pin["version"]["head"], pin["parent"])]
        else:
            members = targets(job)
        for iid, version, head, parent in members:
            counts[iid, version] += 1
            reason = row["reason"]
            result = row["result"]
            ended = row["ended"]
            attempt = dict(id=row["id"], number=counts[iid, version], version=version, head=head,
                           created=row["created"], started=row["started"], reconciled=ended)
            if kind == "review":
                receipt = journal.receipt(iid, version, jobs.label(row["id"], row["thread"]))
                if receipt:
                    ended = receipt.get("completed_at") or ended
                    reason = receipt.get("retry_reason")
                    result = "interrupted" if reason else "completed"
                elif ended and not reason:
                    result = "completed"
            else:
                if result:
                    ended = pin.get("recorded_at") or ended
                    reason = row["member_reason"]
                attempt.update(parent=parent, sha=row["sha"], chat_url=threads.url(row["thread"]))
            if not result:
                if reason:
                    result = "interrupted"
                else:
                    result = "running" if row["started"] else "starting"
            attempt.update(ended=ended, result=result, reason=reason)
            history[iid].append(attempt)
    return waiting, history


def current(history, version):
    """Only credit publication across revisions when the observed head is its output."""
    if not version:
        return []
    return [a for a in history if a["version"] == version["id"] or (
        a["result"] == "published" and a["sha"] == version["head"]
    )]


def failure(attempts):
    for attempt in reversed(attempts):
        if attempt["result"] == "interrupted":
            return attempt["reason"]
        if attempt["result"] not in ("running", "starting"):
            break


def autofix(row, waiting, history):
    version = row["version"]
    current_jobs = current(history[row["iid"]], version)
    latest = current_jobs[-1] if current_jobs else {}
    result = latest.get("result")
    pending = waiting.get((row["iid"], version["id"])) if version else None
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
        state = "retry" if pending or not latest["reconciled"] else "interrupted"
    elif pending and result != "prepared":
        parent = pending["parent"]
        state, since = "pending", pending["since"]
        reason = None
        if row["agent"]["state"] in ACTIVE or (
                row["agent"]["reason"] == "changed" and not row["needs_rebase"]
                and not (row["ci"] and row["ci"]["state"] == "failed")):
            state = "wait_review"
    else:
        state = result or "idle"
    return dict(state=state, since=since, reason=reason, parent=parent,
                attempts=len(current_jobs), last_error=failure(current_jobs),
                chat_url=latest.get("chat_url"), sha=latest.get("sha"))


ACTIVE = {"starting", "reviewing", "delta", "series", "follow_up", "reconcile", "releasing"}
