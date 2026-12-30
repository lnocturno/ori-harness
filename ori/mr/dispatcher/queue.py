"""Schedule rebases and failing checks first, preserving arrival order within each group."""

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ori.project import registry

from . import plan, store

DESKTOP_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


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
            WHERE project=? AND scope=? AND kind=? AND iid=?
        """, (job.project, job.scope, job.kind, job.iid)).fetchone()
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
                        for member in job.remote_targets()}
    for job, group in groups:
        state = task_state(db, job)
        changed = any(r["reason"] == "changed" and (job.scope, r["iid"]) in waiting
                      for r in group if r["actionable"])
        work = Work(job, state, changed and not job.before_review)
        # Keep editable branches free even when a repair is waiting for a slot
        # or cannot retry until the next round.
        if work.due and job.before_review:
            deferred_reviews.update(job.remote_targets())
        yield work
    for job in reviews:
        yield Work(job, task_state(db, job), (job.scope, job.iid) in deferred_reviews)


def observe(db, job, turn):
    spec = json.dumps(asdict(job))
    row = db.execute("""
        INSERT INTO tasks(project,scope,kind,iid,spec,state,queued,reason)
        VALUES (?,?,?,?,?,'PENDING',?,?)
        ON CONFLICT(project,scope,kind,iid) DO UPDATE SET
          visible=1, spec=excluded.spec, state='PENDING',
          reason=coalesce(excluded.reason,reason),
          queued=CASE WHEN state='DONE' THEN excluded.queued ELSE queued END
        WHERE state!='RUNNING'
        RETURNING id
    """, (job.project, job.scope, job.kind, job.iid, spec, turn, job.retry_reason)).fetchone()
    # Each fresh inventory already retries an unchanged missing discussion.
    # Reserve a worker only when the monitor has work beyond that read.
    if row and not job.retry_reason:
        return row["id"]


def launch_profile(db, job, profiles):
    # A saved review plan takes precedence even if its discussions changed.
    if job.profile:
        return job.profile
    # Startup can fail before the first claim. Ignore unstarted launches.
    previous = db.execute("""
        SELECT a.spec FROM attempts a JOIN tasks t ON t.id=a.task
        WHERE t.project=? AND t.scope=? AND t.kind=? AND t.iid=? AND a.started IS NOT NULL
        ORDER BY a.number DESC LIMIT 1
    """, (job.project, job.scope, job.kind, job.iid)).fetchone()
    if previous:
        prior = store.task(previous)
        if prior.profile and prior.key == job.key and prior.plan_id == job.plan_id:
            return prior.profile
    return profiles[job.kind]


def reserve(db, task, turn):
    row = db.execute("""UPDATE tasks SET state='RUNNING', tries=tries+1, reason=NULL
                        WHERE id=? AND state='PENDING' RETURNING spec,tries""", (task,)).fetchone()
    job = store.task(row)
    attempt = db.execute("""INSERT INTO attempts(task,round,number,spec,cwd) VALUES (?,?,?,?,?)
                            RETURNING *""",
                         (task, turn, row["tries"], row["spec"], str(Path.cwd()))).fetchone()
    return dict(store.attempt(attempt), profile=job.profile)


def dependencies(pending, owners, reserved):
    """Include reservations made this turn, even for work that was eligible at selection."""
    running = {(job.project, job.key) for job in owners}
    for work in pending:
        job = work.job
        if (job.project, job.key) in running:
            continue
        if job.kind == "review":
            if work.deferred or (job.scope, job.iid) in reserved.fixing:
                yield job.project, job.key, job.iid, "autofix"
            elif job.retry_reason:
                yield job.project, job.key, job.iid, "discussion"
        else:
            blocked = reserved.blocked_tree(job)
            for iid, *_ in job.targets:
                if work.deferred or (job.scope, iid) in reserved.reviewing:
                    yield job.project, job.key, iid, "review"
                elif blocked:
                    yield job.project, job.key, iid, "stack"


def record_waits(db, pending, owners, busy, turn, partial):
    """Keep the first observation of each continuous wait separate from queue priority."""
    reserved = plan.Reservations(busy, owners)
    current = set(dependencies(pending, owners, reserved))
    previous = {tuple(row) for row in db.execute(
        "SELECT project,task_key,iid,dependency FROM waits")}
    if partial:
        observed = {(work.job.project, work.job.key) for work in pending}
        # Even when inventory is incomplete, the ledger knows every author reservation.
        blocked = {(job.project, job.key) for job in map(store.task, store.pending(db))
                   if job.kind == "autofix" and reserved.blocked_tree(job)}
        previous = {key for key in previous if key[:2] in observed
                    or (key[3] == "stack" and key[:2] not in blocked)}
    db.executemany("DELETE FROM waits WHERE project=? AND task_key=? AND iid=? AND dependency=?",
                   previous - current)
    db.executemany("INSERT INTO waits SELECT ?,?,?,?,created FROM rounds WHERE id=?",
                   [(*key, turn) for key in current - previous])


def schedule(db, observed, turn, profiles):
    reviews, groups, busy, errors = observed
    capacity = limits()
    running = store.active(db)
    active = [store.task(r) for r in running]
    # A partial scan can add work but cannot retire unseen requests. Only
    # candidates positively observed in this round can consume a slot.
    partial = bool(errors)
    if not partial:
        db.execute("UPDATE tasks SET visible=0 WHERE state='PENDING' AND queued<=?", (turn,))
    eligible = {}
    pending = []
    for work in workflow(db, reviews, groups, active=active):
        if work.due:
            pending.append(work)
            profile = launch_profile(db, work.job, profiles)
            job = replace(work.job, profile=profile)
            ident = observe(db, job, turn)
            if ident and not work.deferred:
                if profile["effort"] not in DESKTOP_EFFORTS:
                    errors.append(f"{job.title}: unsupported saved Desktop effort")
                    continue
                eligible[ident] = job
    ordered = [(row["id"], eligible[row["id"]]) for row in store.pending(db)
               if row["id"] in eligible and row["queued"] <= turn]
    ordered.sort(key=lambda pair: not pair[1].before_review)
    selected = plan.select(ordered, busy, active, capacity)
    launch = [reserve(db, ident, turn) for ident in selected]
    owners = active + [eligible[ident] for ident in selected]
    record_waits(db, pending, owners, busy, turn, partial=partial)
    return dict(launch=launch, limits=capacity, pending=store.waiting(db),
                active=[store.attempt(row) for row in running], errors=errors)
