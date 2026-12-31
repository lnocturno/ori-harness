"""Transactional dispatch, worker ownership and recovery across dispatcher turns."""

import json
import subprocess
import time
from contextlib import contextmanager

from ori.agents.codex import runs, threads
from ori.agents.codex import state as codex
from ori.mr import inventory
from ori.mr import state as journal
from ori.mr.forge import bind
from ori.mr.review.candidates import candidates
from ori.mr.review.plan import role_of
from ori.mr.review.session import Claims, Review, StaleReview
from ori.mr.review.tasks import ROLES
from ori.project import registry

from . import author, store
from .store import task

START_TIMEOUT = 600
WORKER_REASONS = ("cyber_policy", "turn_aborted", "system_error", "forge_error",
                  "revision_changed", "claim_lost", "interrupted")
REASONS = (*WORKER_REASONS, "launch_timeout", "start_timeout", "start_error",
           "not_started", "claim_declined", "missing_receipt", "missing_thread")


def owner(db, ident, thread, *, start=False):
    """The worker may register before Desktop returns its ID to the dispatcher."""
    if not threads.url(thread):
        raise ValueError("expected a local Codex thread")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM attempts WHERE id=?", (ident,)).fetchone()
        if not row or row["ended"] is not None or row["thread"] not in (thread, None):
            raise ValueError("unknown, finished or differently owned assignment")
        if row["thread"] == thread and not start:
            return
        if row["started"] is not None or time.time() - row["created"] > START_TIMEOUT:
            raise ValueError("assignment already started or expired")
        with codex.reader() as state:
            meta = state.execute("""
                SELECT 1 FROM threads WHERE id=? AND cwd=? AND created_at>=?
                AND thread_source='agent_created_thread' AND agent_role IS NULL
                AND archived=0 AND name=?
            """, (thread, row["cwd"], row["created"], task(row).title)).fetchone()
        if not meta:
            raise ValueError("unexpected worker chat, project or title")
        db.execute("UPDATE attempts SET thread=?, started=? WHERE id=?",
                   (thread, int(time.time()) if start else None, ident))
        return task(row)


def record_interruption(db, ident, when, detail=None):
    """Keep the worker's report, or the observed end if it stopped silently."""
    db.execute("""CREATE TABLE IF NOT EXISTS attempt_reports (
        attempt INTEGER PRIMARY KEY, reported INTEGER, detail TEXT
    )""")
    db.execute("INSERT INTO attempt_reports VALUES (?, ?, ?)", (ident, when, detail))


def stopped_at(results):
    return max(turn["ended"] for _, turn in results)


def report(db, ident, reason, detail=None):
    if reason not in REASONS:
        raise ValueError("unknown interruption code")
    detail = " ".join(detail.split())[:200] if detail else None
    with db:
        result = db.execute("""UPDATE attempts SET reason=? WHERE id=? AND thread=?
                               AND started IS NOT NULL AND ended IS NULL AND reason IS NULL""",
                            (reason, ident, threads.current_thread()))
        if not result.rowcount:
            raise ValueError("expected your running assignment without an interruption")
        record_interruption(db, ident, int(time.time()), detail)


@contextmanager
def reviewer(job):
    entry = registry.load().projects[job.project]
    root = entry.checkout()
    project, api = bind.open_forge(root, "review", expected=job.project)
    if api.scope != job.scope:
        raise ValueError("project or account changed")
    with journal.writer(job.project) as db:
        review = Review(api, db, bind.review_messages(project),
                        kernel_review=project.kernel_review, profile=job.profile)
        yield review, root, project, entry


def label(ident, thread):
    return f"dispatcher-{ident}@{thread}"


def start(db, ident):
    thread = threads.current_thread()
    job = owner(db, ident, thread, start=True)
    try:
        return acquire(db, ident, thread, job)
    except inventory.ERRORS as exc:
        # Never copy subprocess arguments, API bodies or tokens into the queue.
        timeout = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
        timeout |= any(w in str(exc).lower() for w in ("timeout", "timed out", "deadline exceeded"))
        detail = "timeout" if timeout else type(exc).__name__
        service = "GitHub" if "#" in job.title else "GitLab"
        report(db, ident, "start_timeout" if timeout else "start_error",
               f"{service} start {detail}")
        raise


def acquire(db, ident, thread, job):
    if job.kind == "review":
        with reviewer(job) as (review, root, project, entry):
            if not entry.reviews:
                raise ValueError("review monitoring disabled")
            context = project.review_context()
            try:
                result = review.start(job.iid, job.version, worker=label(ident, thread),
                                      scheduled=True, reserved_plan=job.plan_id,
                                      include_own=entry.include_own,
                                      review_existing=entry.review_existing)
            except StaleReview:
                result = {"claimed": False, "reason": "revision changed"}
            if result["claimed"]:
                return {**result, **context, "repository": str(root), "project_name": job.project,
                        "project": review.api.project, "status": "PASS"}
        reason = result["reason"]
    else:
        entry = registry.load().projects[job.project]
        if not entry.autofix:
            raise ValueError("autofix disabled")
        root = entry.checkout()
        project, api = bind.open_forge(root, "review", expected=job.project)
        group = author.start(db, ident, job, project, api, entry.selected(job.scope))
        if group:
            return dict(status="PASS", project=job.project, repository=str(root),
                        forge=project.forge, account=api.user_id, requests=group)
        reason = "stack changed"
    report(db, ident, "claim_declined", reason)
    return dict(status="PASS", claimed=False, reason=reason)


def reconcile_review(row, job, info, ended_roles):
    """The project commit survives rollback of the scheduling turn."""
    owner = label(row["id"], row["thread"])
    info["released"] = False
    with journal.reader(job.project) as db:
        state = journal.ReviewJournal(db, job.scope)
        receipt = state.receipt(job.iid, job.version, owner)
        if receipt:
            return receipt
        claim = db.execute("""
            SELECT token, expires, plan FROM claims WHERE scope=? AND iid=?
            AND json_extract(plan,'$.worker')=? AND json_extract(plan,'$.version.id')=?
        """, (job.scope, job.iid, owner, job.version)).fetchone()
    if not claim:
        return None
    token, expires, raw = claim
    plan = json.loads(raw)
    if token and expires > time.time():
        # Release only this attempt's token. Completion may win the request lock.
        with journal.writer(job.project) as db:
            session = Claims(db, job.scope)
            result = session.release(job.iid, token, ended_roles=ended_roles, skip_locked=True)
            if result is None:
                raise ValueError("request is busy")
            if not result["released"]:
                return session.state.receipt(job.iid, job.version, owner)
            info["released"] = True
            current = session.state.current_claim(job.iid)
            if (current and current[1].get("worker") == owner
                    and current[1]["version"]["id"] == job.version):
                plan = current[1]
    if passes := plan.get("passes"):
        info["progress"] = dict(
            completed=list(passes["results"]), required=len(passes["required"]),
            candidates=sum(1 for _ in candidates(passes)), ready=bool(passes.get("ready")),
            published=sum(d["status"] == "published"
                          for d in passes.get("decisions", {}).values()),
            note_due=bool(passes.get("note_due")),
        )


def interruption(reason, terminal):
    if terminal == "cyber_policy" or (not reason and terminal != "idle"):
        return terminal
    return reason


def finish(db, row, turn, terminal, *, turns=()):
    job = task(row)
    info = store.attempt(row)
    reason = interruption(row["reason"], terminal)
    if row["started"] and job.kind == "review":
        # A superseding push retires grants. Only actual failed reviewer
        # turns spend credit when recovering a missing coordinator report.
        ignored = {"idle"}
        if row["reason"] == "revision_changed":
            ignored.add("turn_aborted")
        ended_roles = {t["role"] for t in turns if role_of(t["role"]) in ROLES
                       and t["outcome"] not in ignored}
        receipt = reconcile_review(row, job, info, ended_roles)
        if receipt:
            info["review"] = receipt
            reason = "missing_thread" if receipt.get("retry_reason") else None
        else:
            reason = reason or "missing_receipt"
    elif row["started"]:
        members = author.outcomes(db, row["id"])
        info["members"] = members
        missing = author.interruption(members)
        reason = (reason or missing) if missing else None
    else:
        reason = reason or "not_started"
    state = "PENDING" if reason else "DONE"
    db.execute("""UPDATE attempts SET ended=unixepoch(), reason=?, archived=thread IS NULL
                  WHERE id=?""", (reason, row["id"]))
    queued = turn if job.kind == "review" else turn + 1
    db.execute("UPDATE tasks SET state=?, queued=?, reason=? WHERE id=?",
               (state, queued, reason, row["task"]))
    return dict(info, state=state, reason=reason)


def review_turns(results):
    """Only direct reviewer assignments can supply a role outcome."""
    turns = []
    for path, result in results:
        if path is None:
            role = "coordinator"
        else:
            parent, _, name = path.rpartition("/")
            name = name.partition("_")[0]
            known = name == "triage" or role_of(name) in ROLES
            role = name if parent == "/root" and known else "other"
        turns.append(dict(role=role, **result))
    return turns


def record_runs(db, ident, turns):
    """Keep actual terminal outcomes even when the worker receipt takes precedence."""
    db.execute("INSERT INTO review_runs VALUES (?, ?)",
               (ident, json.dumps(turns, separators=(",", ":"))))


def reconcile(db, local, turn):
    finished, archive, errors = [], [], []
    for row in db.execute("SELECT * FROM attempts WHERE archived=0 ORDER BY id").fetchall():
        thread = row["thread"]
        if not thread:
            if time.time() - row["created"] > START_TIMEOUT:
                finished.append(finish(db, row, turn, "launch_timeout"))
            continue
        meta = local.execute("""
            SELECT archived,is_pinned,name,cwd FROM threads WHERE id=?
            AND thread_source='agent_created_thread' AND agent_role IS NULL
        """, (thread,)).fetchone()
        if not meta:
            continue
        archived, pinned, name, cwd = meta
        if archived and row["ended"]:
            db.execute("UPDATE attempts SET archived=1 WHERE id=?", (row["id"],))
            continue
        terminal = runs.terminal(local, thread)
        if not terminal:
            continue
        if not archived and not pinned and name == task(row).title and cwd == row["cwd"]:
            archive.append(dict(thread=thread, title=name))
        if not row["ended"]:
            outcome, results = terminal
            turns = review_turns(results) if task(row).kind == "review" else []
            try:
                result = finish(db, row, turn, outcome, turns=turns)
                finished.append(result)
            except inventory.ERRORS as exc:
                errors.append(f"{task(row).title}: {exc}")
            else:
                if task(row).kind == "autofix":
                    if result["reason"] and not row["reason"]:
                        record_interruption(db, row["id"], stopped_at(results))
                else:
                    record_runs(db, row["id"], turns)
                    finished[-1]["stopped_roles"] = [
                        r["role"] for r in turns if r["outcome"] != "idle"
                    ]
    return dict(finished=finished, archive=archive, errors=errors)
