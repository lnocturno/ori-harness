"""Schedule rebases and failing checks first, preserving arrival order within each group."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from ori.project import registry

from . import plan, store


def limits():
    path, config = registry.settings()
    custom = config.get("dispatcher", {})
    if not isinstance(custom, dict) or custom.keys() - {"max_workers"}:
        raise ValueError(f"{path}: expected only max_workers in [dispatcher]")
    total = custom.get("max_workers", 10)
    if type(total) is not int or total < 1:
        raise ValueError(f"{path}: expected positive max_workers in [dispatcher]")
    return dict(total=total)


@dataclass(frozen=True)
class Work:
    job: plan.Task
    state: str
    deferred: bool

    @property
    def due(self):
        return self.state in ("NEW", "PENDING")


def task_state(db, job):
    """Keep live ownership and suppress unchanged, completed author work."""
    if db is not None:
        row = db.execute("""
            SELECT state, json_extract(spec,'$.key') FROM tasks
            WHERE scope=? AND kind=? AND iid=?
        """, (job.scope, job.kind, job.iid)).fetchone()
        if row and row[1] == job.key:
            # Only the review journal can acknowledge the visible revision and
            # its discussions. A finished worker cannot clear a missing report.
            if job.kind == "review" and row[0] == "DONE":
                return "NEW"
            return row[0]
    return "NEW"


def workflow(db, reviews, groups, *, active):
    """Plan dependencies without reserving workers or changing the queue."""
    waiting = {(job.scope, job.iid) for job in reviews}
    deferred_reviews = {member for job in active if job.kind == "autofix"
                        for member in job.identities()}
    for job, group in groups:
        state = task_state(db, job)
        changed = any(r["reason"] == "changed" and (job.scope, r["iid"]) in waiting
                      for r in group)
        work = Work(job, state, changed and not job.before_review)
        # Keep the whole stack free even when a repair is waiting for a slot
        # or cannot retry until the next round.
        if work.due and job.before_review:
            deferred_reviews.update(job.identities())
        yield work
    for job in reviews:
        yield Work(job, task_state(db, job), (job.scope, job.iid) in deferred_reviews)


def observe(db, job, turn):
    spec = json.dumps(asdict(job))
    row = db.execute("""
        INSERT INTO tasks(scope,kind,iid,spec,state,queued,reason) VALUES (?,?,?,?,'PENDING',?,?)
        ON CONFLICT(scope,kind,iid) DO UPDATE SET
          visible=1, spec=excluded.spec, state='PENDING',
          reason=coalesce(excluded.reason,reason),
          queued=CASE WHEN state='DONE' THEN excluded.queued ELSE queued END
        WHERE state!='RUNNING'
        RETURNING id
    """, (job.scope, job.kind, job.iid, spec, turn, job.retry_reason)).fetchone()
    # Each fresh inventory already retries an unchanged missing discussion.
    # Reserve a worker only when the monitor has work beyond that read.
    if row and not job.retry_reason:
        return row["id"]


def reserve(db, task, turn):
    row = db.execute("""UPDATE tasks SET state='RUNNING', tries=tries+1, reason=NULL
                        WHERE id=? AND state='PENDING' RETURNING spec,tries""", (task,)).fetchone()
    attempt = db.execute("""INSERT INTO attempts(task,round,number,spec,cwd) VALUES (?,?,?,?,?)
                            RETURNING *""",
                         (task, turn, row["tries"], row["spec"], str(Path.cwd()))).fetchone()
    return store.attempt(attempt)


def dependencies(pending, owners, busy):
    """Include reservations made this turn, even for work that was eligible at selection."""
    reviewing = set(busy)
    fixing = set()
    for job in owners:
        (reviewing if job.kind == "review" else fixing).update(job.identities())
    for work in pending:
        job = work.job
        if job.kind == "review":
            if work.deferred or (job.scope, job.iid) in fixing:
                yield job.key, job.iid, "autofix"
            elif job.retry_reason:
                yield job.key, job.iid, "discussion"
        else:
            for iid, *_ in job.targets:
                if work.deferred or (job.scope, iid) in reviewing:
                    yield job.key, iid, "review"


def record_waits(db, pending, owners, busy, partial):
    """Keep the first observation of each continuous wait separate from queue priority."""
    current = set(dependencies(pending, owners, busy))
    previous = {tuple(row) for row in db.execute("SELECT task_key,iid,dependency FROM waits")}
    if partial:
        observed = {work.job.key for work in pending}
        previous = {key for key in previous if key[0] in observed}
    db.executemany("DELETE FROM waits WHERE task_key=? AND iid=? AND dependency=?",
                   previous - current)
    db.executemany("INSERT INTO waits VALUES (?,?,?,unixepoch())", current - previous)


def schedule(db, observed, turn):
    reviews, groups, busy, errors = observed
    capacity = limits()
    running = store.active(db)
    active = [store.task(r) for r in running]
    # A partial scan can add work but cannot retire unseen requests. Only
    # candidates positively observed in this round can consume a slot.
    if not errors:
        db.execute("UPDATE tasks SET visible=0 WHERE state='PENDING' AND queued<=?", (turn,))
    eligible = {}
    pending = []
    for work in workflow(db, reviews, groups, active=active):
        if work.due:
            pending.append(work)
            ident = observe(db, work.job, turn)
            if ident and not work.deferred:
                eligible[ident] = work.job
    # A refill must not create a tight retry loop on the same assignment.
    attempted = {r[0] for r in db.execute("SELECT task FROM attempts WHERE round=?", (turn,))}
    ordered = [(row["id"], eligible[row["id"]]) for row in store.pending(db)
               if row["id"] in eligible and row["id"] not in attempted and row["queued"] <= turn]
    ordered.sort(key=lambda pair: not pair[1].before_review)
    selected = plan.select(ordered, busy, active, capacity)
    launch = [reserve(db, ident, turn) for ident in selected]
    owners = active + [eligible[ident] for ident in selected]
    record_waits(db, pending, owners, busy, partial=bool(errors))
    return dict(launch=launch, limits=capacity, pending=store.waiting(db),
                active=[store.attempt(row) for row in running], errors=errors)
