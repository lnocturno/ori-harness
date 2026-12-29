"""Project the dispatch ledger onto individual requests without opening a writer."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from itertools import groupby

from ori.agents.codex import runs, threads
from ori.mr.dispatcher import author, jobs, store
from ori.mr.model import LINEAGE
from ori.mr.review.plan import role_of
from ori.mr.review.tasks import ROLES


@contextmanager
def reader(*, timeout=5.0):
    path = store.path()
    if not path.exists():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def last_round(db):
    if db is not None:
        row = db.execute("""
            SELECT id, created,
                   CASE WHEN report IS NULL THEN 'DISPATCHING'
                        ELSE json_extract(report,'$.status') END AS status,
                   (SELECT count(*) FROM (
                       SELECT DISTINCT w.project, w.task_key
                       FROM tasks t JOIN waits w ON w.project=t.project
                           AND w.task_key=json_extract(t.spec,'$.key')
                       WHERE t.visible AND t.state='PENDING'
                   )) AS waiting_tasks
            FROM rounds ORDER BY id DESC LIMIT 1
        """).fetchone()
        if row:
            return dict(row)


def reservations(db):
    """Sample each reserved worker tree once, including finished but unreleased chats."""
    rows = store.active(db) if db is not None else []
    stopped, authors = {}, defaultdict(list)
    for row in rows:
        ident = row["id"]
        job = store.task(row)
        if row["thread"] and (terminal := runs.observed(row["thread"])):
            stopped[ident] = terminal
            if job.kind == "autofix" and not author.interruption(author.outcomes(db, ident)):
                continue
        if job.kind == "autofix":
            authors[job.scope].append(job)
    return len(rows), stopped, authors


def targets(job):
    if job.kind == "review":
        yield job.iid, job.version, job.head, None
    else:
        yield from job.targets


def review_outcome(row, receipt, report, terminal):
    """A receipt decides success. Only terminal evidence identifies a stopped reviewer."""
    if receipt:
        detail = receipt.get("retry_reason")
        return dict(ended=receipt.get("completed_at"), detail=detail,
                    result="interrupted" if detail else "completed",
                    reason="missing_thread" if detail else None)

    reason = row["reason"]
    turns = json.loads(row["turns"]) if row["turns"] else []
    if not row["ended"] and row["thread"]:
        if terminal:
            outcome, results = terminal
            turns = jobs.review_turns(results)
            reason = jobs.interruption(reason, outcome)
            if not reason:
                reason = "missing_receipt" if row["started"] else "not_started"
        elif row["started"] and (live := runs.running_children(row["thread"])):
            # A coordinator can report an interruption before its reviewers finish.
            roles = [t["role"] for t in jobs.review_turns(live) if role_of(t["role"]) in ROLES]
            return dict(result="running", reason=reason, ended=None, running_roles=roles)
    if not reason:
        result = "completed" if row["ended"] else ("running" if row["started"] else "starting")
        return dict(result=result, reason=None, ended=None)

    ended = max((turn.get("ended", 0) for turn in turns), default=0) or report.get("reported")
    if reason == "launch_timeout":
        ended = row["created"] + jobs.START_TIMEOUT
    outcomes = {t["role"]: t["outcome"] for t in turns if role_of(t["role"]) in ROLES}
    detail = report.get("detail")
    if reason not in jobs.REASONS:
        reason, detail = "interrupted", reason
    return dict(result="interrupted", reason=reason, detail=detail, ended=ended,
                role_outcomes=outcomes)


def wait_clocks(db, name):
    """A read-only view can precede the first scheduling turn that records waits."""
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='waits'").fetchone():
        return {}
    return {(key, iid, dependency): since for key, iid, dependency, since in db.execute(
        "SELECT task_key,iid,dependency,since FROM waits WHERE project=?", (name,))}


def apply_wait_clock(clocks, work, iid, phase):
    # The dispatcher sees claims outside the local journal. Trust only
    # a dependency recorded for this exact task and stack member.
    if work and work.due and phase["state"] == "pending":
        reasons = ("review", "stack") if work.job.kind == "autofix" else ("autofix",)
        for dependency in reasons:
            if (work.job.key, iid, dependency) in clocks:
                phase.update(state="waiting", waiting_for=dependency, since=None)
                break
    if work and phase["state"] == "waiting" and phase["since"] is None:
        phase["since"] = clocks.get((work.job.key, iid, phase["waiting_for"]))


def project(db, name, journal, kind, stopped):
    """Expand stack attempts using each member's pin, including pre-start failures."""
    waiting, history = {}, defaultdict(list)
    if db is None:
        return waiting, history
    params = name, journal.scope, kind
    for row in db.execute("""
        SELECT t.spec,r.created FROM tasks t LEFT JOIN rounds r ON r.id=t.queued
        WHERE t.project=? AND t.scope=? AND t.kind=? AND t.visible AND t.state='PENDING'
    """, params):
        job = store.task(row)
        for iid, version, _, _ in targets(job):
            waiting[iid, version] = dict(since=row["created"])

    reports = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt_reports'").fetchone():
        reports = {r["attempt"]: dict(r) for r in db.execute("""
            SELECT r.* FROM attempt_reports r JOIN attempts a ON a.id=r.attempt
            JOIN tasks t ON t.id=a.task
            WHERE t.project=? AND t.scope=? AND t.kind=?
        """, params)}
    counts = Counter()
    for row in db.execute("""
        SELECT a.*,w.iid,w.pin,w.result,w.sha,w.reason AS member_reason,r.turns
        FROM tasks t JOIN attempts a ON t.id=a.task LEFT JOIN author_work w ON a.id=w.job
        LEFT JOIN review_runs r ON r.attempt=a.id
        WHERE t.project=? AND t.scope=? AND t.kind=? ORDER BY a.id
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
            terminal = stopped.get(row["id"])
            if kind == "review":
                receipt = journal.receipt(iid, version, jobs.label(row["id"], row["thread"]))
                attempt.update(review_outcome(row, receipt, report, terminal))
            else:
                reason, result, ended = row["reason"], row["result"], row["ended"]
                if result:
                    ended = pin.get("recorded_at") or ended
                    reason = row["member_reason"]
                elif terminal:
                    outcome, results = terminal
                    missing = "missing author result" if row["started"] else "not_started"
                    reason = jobs.interruption(reason, outcome) or missing
                    ended = report.get("reported") or jobs.stopped_at(results)
                    result = "interrupted"
                elif reason:
                    ended = report.get("reported") or ended
                    result = "interrupted"
                else:
                    result = "running" if row["started"] else "starting"
                attempt.update(key=job.key, parent=parent, sha=row["sha"], ended=ended,
                               chat_url=threads.url(row["thread"]), result=result,
                               reason=reason, detail=report.get("detail"))
                if pin:
                    attempt["lineage"] = {k: pin["version"][k] for k in LINEAGE}
            history[iid].append(attempt)
    return waiting, history


def phase(state=None, *, since=None, step=None, waiting_for=None, last_error=None):
    """Shared display fields for review and author work."""
    return dict(state=state, since=since, step=step, waiting_for=waiting_for, last_error=last_error)


def head_changes(history):
    """Count transitions between dispatched heads, folding consecutive retries."""
    completed = [any(a["result"] == "completed" for a in attempts)
                 for _, attempts in groupby(history, key=lambda a: a["head"])]
    previous = completed[:-1]
    return dict(total=len(previous), without_completion=previous.count(False))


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
        return last


def author_phase(row, waiting, work, latest, parent):
    result = latest.get("result")
    if row["draft"] or not row["version"]:
        return phase()
    if result in ("running", "starting"):
        since = latest["created"]
        if parent and parent["result"] not in ("published", "no_changes"):
            return phase("waiting", since=since,
                         waiting_for=f"{row['reference'][0]}{latest['parent']}")
        if parent and parent["ended"]:
            since = parent["ended"]
        return phase("running", since=since)
    if result == "interrupted" and not latest["reconciled"]:
        return phase("waiting", waiting_for="dispatcher", since=latest["ended"],
                     last_error=latest["reason"])
    if result == "prepared":
        return phase("prepared")
    if work and work.due:
        if work.deferred or row["review"]["state"] == "running":
            return phase("waiting", waiting_for="review")
        if result != "interrupted":
            queued = waiting.get((row["iid"], row["version"]["id"]))
            since = queued["since"] if queued and work.state == "PENDING" else None
            return phase("pending", since=since)
    if result == "interrupted":
        if work and work.due:
            return phase("pending", since=latest["ended"], last_error=latest["reason"])
        return phase("error", last_error=latest["reason"])
    if result == "published":
        return phase("published", since=latest["ended"])
    return phase()


def owns_stack(attempt):
    """An interrupted worker retains its reservation until the dispatcher releases it."""
    return (attempt["reconciled"] is None and
            attempt["result"] in ("starting", "running", "interrupted"))


def follows_parent(row, active, parent):
    """A parent push in this attempt can change just the child's merge base and revision ID."""
    version = row["version"]
    return (version and "lineage" in active and active["version"] != version["id"]
            and parent["result"] == "published" and parent["sha"] == row["target_tip"]
            and active["head"] == version["head"]
            and all(version[k] == active["lineage"][k] for k in LINEAGE))


def autofix(row, waiting, history, work):
    attempts = history[row["iid"]]
    jobs = current(attempts, row["version"])
    parent = None
    if attempts and attempts[-1]["parent"] and owns_stack(attempts[-1]):
        active = attempts[-1]
        parent = next((a for a in reversed(history[active["parent"]])
                       if a["id"] == active["id"]), None)
        if parent and follows_parent(row, active, parent):
            jobs.append(active)
    # Do not show the next fix while the current author still owns the stack.
    if row.get("published_head"):
        jobs = attempts[-1:]
        work = None
    elif work and work.deferred and row["review"]["waiting_for"] == "autofix":
        work = None
    if work:
        # Keep live workers and unpublished commits visible across input changes.
        jobs = [a for a in jobs if a["key"] == work.job.key
                or owns_stack(a) or a["result"] == "prepared"]
    latest = jobs[-1] if jobs else {}
    status = author_phase(row, waiting, work, latest, parent)
    return dict(status, attempts=len(jobs), result=latest.get("result"),
                reason=latest.get("reason"), parent=latest.get("parent"),
                chat_url=latest.get("chat_url"), sha=latest.get("sha"))


def review_stats(db, *, project=None, scope=None, iid=None):
    """Keep terminal worker turns separate from project assignment measurements."""
    roles = defaultdict(Counter)
    totals = dict(attempts=0, interrupted=0, blocked=0, measured=0, roles=roles)
    if db is None:
        return totals
    where = """WHERE t.kind='review' AND a.ended IS NOT NULL
               AND (? IS NULL OR t.project=?) AND (? IS NULL OR t.scope=?)
               AND (? IS NULL OR t.iid=?)"""
    params = project, project, scope, scope, iid, iid
    totals["attempts"], totals["interrupted"], totals["blocked"] = db.execute(f"""
        SELECT count(*), count(a.reason), count(*) FILTER (WHERE a.reason='cyber_policy')
        FROM attempts a JOIN tasks t ON t.id=a.task {where}
    """, params).fetchone()
    seen = set()
    for name, account, request, version, data in db.execute(f"""
        SELECT t.project,t.scope,t.iid,json_extract(a.spec,'$.version'),r.turns
        FROM attempts a JOIN tasks t ON t.id=a.task JOIN review_runs r ON r.attempt=a.id
        {where} ORDER BY a.id
    """, params):
        totals["measured"] += 1
        for turn in json.loads(data):
            role = role_of(turn["role"])
            stats = roles[role]
            blocked = turn["outcome"] == "cyber_policy"
            stats["runs"] += 1
            stats["blocked"] += blocked
            stats["errors"] += turn["outcome"] not in ("idle", "cyber_policy")
            key = name, account, request, version, role
            if key not in seen:
                stats["first_runs"] += 1
                stats["first_blocked"] += blocked
                seen.add(key)
            stats["seconds"] += turn["seconds"]
            if "input_tokens" in turn:
                stats["metered"] += 1
                for field in ("input_tokens", "cached_input_tokens", "output_tokens"):
                    stats[field] += turn.get(field, 0)
    return totals
