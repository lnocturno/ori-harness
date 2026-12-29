"""Schedule rebases and failing checks first, preserving arrival order within each group."""

import json
from dataclasses import asdict
from pathlib import Path

from ori.project import registry

from . import plan, store

LIMITS = {"max_reviews": 10, "max_autofixes": 3, "max_workers": 12}


def limits():
    path, config = registry.settings()
    custom = config.get("dispatcher", {})
    if not isinstance(custom, dict) or custom.keys() - LIMITS.keys() or any(
        type(n) is not int or n < 1 for n in custom.values()
    ):
        raise ValueError(f"{path}: expected positive [dispatcher] limits: {', '.join(LIMITS)}")
    values = LIMITS | custom
    return dict(review=values["max_reviews"], autofix=values["max_autofixes"],
                total=values["max_workers"])


def observe(db, job, turn):
    spec = json.dumps(asdict(job))
    row = db.execute("""
        INSERT INTO tasks(scope,kind,iid,spec,state,queued,reason) VALUES (?,?,?,?,'PENDING',?,?)
        ON CONFLICT(scope,kind,iid) DO UPDATE SET
          visible=1, spec=excluded.spec, state='PENDING',
          reason=coalesce(excluded.reason,reason),
          queued=CASE WHEN state='DONE' THEN excluded.queued ELSE queued END
        WHERE state='PENDING' OR (state='DONE' AND json_extract(spec,'$.key')!=?)
        RETURNING id
    """, (job.scope, job.kind, job.iid, spec, turn, job.retry_reason, job.key)).fetchone()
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


def schedule(db, observed, turn):
    reviews, groups, busy, errors = observed
    capacity = limits()
    running = store.active(db)
    # A partial scan can add work but cannot retire unseen requests. Only
    # candidates positively observed in this round can consume a slot.
    if not errors:
        db.execute("UPDATE tasks SET visible=0 WHERE state='PENDING' AND queued<=?", (turn,))
    eligible = {}
    waiting = {(job.scope, job.iid) for job in reviews}
    deferred_reviews = set()
    for job, group in groups:
        ident = observe(db, job, turn)
        if not ident:
            continue
        if job.before_review:
            # Keep the whole stack free even when the repair is waiting
            # for a slot or cannot retry until the next round.
            deferred_reviews.update(job.identities())
        elif any(r["reason"] == "changed" and (job.scope, r["iid"]) in waiting for r in group):
            continue
        eligible[ident] = job
    for job in reviews:
        ident = observe(db, job, turn)
        if ident and (job.scope, job.iid) not in deferred_reviews:
            eligible[ident] = job
    ordered = [(row["id"], eligible[row["id"]]) for row in store.pending(db)
               if row["id"] in eligible and row["queued"] <= turn]
    ordered.sort(key=lambda pair: not pair[1].before_review)
    selected = plan.select(ordered, busy, [store.task(r) for r in running], capacity)
    launch = [reserve(db, ident, turn) for ident in selected]
    return dict(launch=launch, limits=capacity, pending=store.waiting(db),
                active=[store.attempt(row) for row in running], errors=errors)
