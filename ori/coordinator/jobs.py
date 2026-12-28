"""Transactional dispatch, worker ownership and recovery across scheduler turns."""

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from ori.agents.codex import runs, threads
from ori.agents.codex import state as codex
from ori.mr import inventory
from ori.mr import state as journal
from ori.mr.forge import bind
from ori.mr.review.session import Review, StaleReview
from ori.project import registry

from . import plan

LIMITS = {"max_reviews": 10, "max_autofixes": 3, "max_workers": 12}
OUTCOMES = ("completed", "failed", "blocked", "superseded")
START_TIMEOUT = 600
RETRY_DELAY = 900


def limits():
    path, config = registry.settings()
    custom = config.get("coordinator", {})
    if not isinstance(custom, dict) or custom.keys() - LIMITS.keys() or any(
        type(n) is not int or n < 1 for n in custom.values()
    ):
        raise ValueError(f"{path}: expected positive [coordinator] limits: {', '.join(LIMITS)}")
    values = LIMITS | custom
    return dict(review=values["max_reviews"], autofix=values["max_autofixes"],
                total=values["max_workers"])


@contextmanager
def ledger():
    path = journal.state_file().with_name("coordinator.sqlite3")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, spec TEXT NOT NULL, fingerprint TEXT NOT NULL,
            cwd TEXT NOT NULL, created INTEGER NOT NULL, phase TEXT NOT NULL,
            thread TEXT UNIQUE, outcome TEXT, ended INTEGER, archived INTEGER DEFAULT 0
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS history ON jobs(fingerprint)")
        yield db


def task(row):
    return plan.Task(**json.loads(row["spec"]))


def describe(row):
    job = task(row)
    return dict(id=row["id"], title=job.title, kind=job.kind, project=job.project,
                iid=job.iid, state=row["phase"], thread=row["thread"])


def active(db):
    return db.execute("SELECT * FROM jobs WHERE ended IS NULL ORDER BY id").fetchall()


def schedule(db, observed, dispatch):
    reviews, groups, busy, errors = observed
    capacity = limits()
    now = int(time.time())
    with db:
        # Never hold the scheduler write lock across a forge request.
        db.execute("BEGIN IMMEDIATE")
        running = active(db)
        blocked = []

        def eligible(job):
            last = db.execute(
                "SELECT phase,ended FROM jobs WHERE fingerprint=? ORDER BY id DESC LIMIT 1",
                (job.key,)).fetchone()
            if not last:
                return True
            if last["phase"] in ("blocked", "cyber_policy"):
                blocked.append(job.title)
                return False
            if last["phase"] == "failed":
                return now - last["ended"] >= RETRY_DELAY
            return last["phase"] == "superseded"

        reviews = [j for j in reviews if eligible(j)]
        fixes = []
        for job, group in groups:
            if not eligible(job):
                continue
            # Recheck an updated head before acting again on its old discussions.
            if not any(r["failed_ci"] or r["needs_rebase"] for r in group):
                if any(r["reason"] == "changed" and any(
                    j.scope == job.scope and j.iid == r["iid"] for j in reviews
                ) for r in group):
                    continue
            fixes.append(job)
        selected = plan.select(reviews, fixes, busy, [task(r) for r in running], capacity)
        launch = []
        for job in selected:
            item = dict(kind=job.kind, project=job.project, iid=job.iid, title=job.title)
            if dispatch:
                item["id"] = db.execute("""
                    INSERT INTO jobs (spec,fingerprint,cwd,created,phase)
                    VALUES (?,?,?,?,'ready')
                """, (json.dumps(asdict(job)), job.key, str(Path.cwd()), now)).lastrowid
            launch.append(item)
    return dict(status="INCOMPLETE" if errors else "PASS", errors=errors,
                running=len(running), limits=capacity, blocked=blocked, launch=launch)


def owner(db, ident, thread, *, start=False):
    """The worker may register before Desktop returns its ID to the scheduler."""
    if not threads.url(thread):
        raise ValueError("expected a local Codex thread")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
        if not row or row["ended"] is not None or row["thread"] not in (thread, None):
            raise ValueError("unknown, finished or differently owned assignment")
        if row["thread"] == thread and not start:
            return
        if row["phase"] != "ready" or time.time() - row["created"] > START_TIMEOUT:
            raise ValueError("assignment already started or expired")
        with codex.reader() as state:
            meta = state.execute("""
                SELECT 1 FROM threads WHERE id=? AND cwd=? AND created_at>=?
                AND thread_source='agent_created_thread' AND agent_role IS NULL
                AND archived=0 AND name=?
            """, (thread, row["cwd"], row["created"], task(row).title)).fetchone()
        if not meta:
            raise ValueError("unexpected worker chat, project or title")
        db.execute("UPDATE jobs SET thread=?, phase=? WHERE id=?",
                   (thread, "running" if start else "ready", ident))
        return task(row)


def report(db, ident, outcome):
    with db:
        if outcome == "completed":
            row = db.execute("SELECT spec FROM jobs WHERE id=?", (ident,)).fetchone()
            if row and task(row).kind == "review":
                raise ValueError("only ori mr review complete can finish a review")
        result = db.execute("""UPDATE jobs SET outcome=? WHERE id=? AND thread=?
                               AND phase='running' AND outcome IS NULL""",
                            (outcome, ident, threads.current_thread()))
        if not result.rowcount:
            raise ValueError("expected your running assignment without an outcome")


@contextmanager
def reviewer(job):
    entry = registry.load().projects[job.project]
    root = entry.checkout()
    project, api = bind.open_forge(root, "review", expected=job.project)
    if api.scope != job.scope:
        raise ValueError("project or account changed")
    with closing(sqlite3.connect(journal.state_file(), timeout=30)) as db:
        review = Review(api, db, bind.review_messages(project), kernel_review=project.kernel_review)
        yield review, root, project, entry


def label(ident, thread):
    return f"coordinator-{ident}@{thread}"


def start(db, ident):
    thread = threads.current_thread()
    job = owner(db, ident, thread, start=True)
    if job.kind == "review":
        with reviewer(job) as (review, root, project, entry):
            if not entry.monitor:
                raise ValueError("review monitoring disabled")
            context = project.review_context()
            try:
                result = review.start(job.iid, job.version, worker=label(ident, thread),
                                      include_own=entry.include_own,
                                      review_existing=entry.review_existing)
            except StaleReview:
                result = {"claimed": False}
            if result["claimed"]:
                return {**result, **context, "repository": str(root), "project_name": job.project,
                        "project": review.api.project, "status": "PASS"}
    else:
        entries = inventory.registered(job.project)
        for name, result, error in inventory.collect(entries, refresh=True, required=True):
            if error or not result:
                raise ValueError(error or "missing project inventory")
            root, project, data = result
            with journal.reader() as source:
                state = journal.ReviewJournal(source, data["scope"])
                _, groups, _ = plan.candidates(name, entries[name], project, data, state)
            for candidate, group in groups:
                if candidate.key == job.key:
                    return dict(status="PASS", project=name, repository=str(root),
                                forge=project.forge, account=data["user_id"], requests=group)
    report(db, ident, "superseded")
    return dict(status="PASS", superseded=True)


def review_completed(row, job):
    with journal.reader() as db:
        return journal.ReviewJournal(db, job.scope).completed(
            job.iid, job.version, label(row["id"], row["thread"])
        )


def release(row, job):
    """Only take the original token into the normal per-request release operation."""
    with journal.reader() as db:
        claim = db.execute("""
            SELECT token FROM claims WHERE scope=? AND iid=? AND token IS NOT NULL
            AND expires>unixepoch() AND json_extract(plan,'$.worker')=?
            AND json_extract(plan,'$.version.id')=?
        """, (job.scope, job.iid, label(row["id"], row["thread"]), job.version)).fetchone()
    if not claim:
        return False
    with reviewer(job) as (review, *_):
        result = review.release(job.iid, claim[0], skip_locked=True)
        if result is None:
            raise ValueError("request is busy")
        return result["released"]


def finish(db, row, outcome):
    with db:
        if outcome == "failed":
            recent = db.execute("""SELECT phase FROM jobs WHERE fingerprint=? AND id<?
                                   ORDER BY id DESC LIMIT 2""",
                                (row["fingerprint"], row["id"])).fetchall()
            if [r[0] for r in recent] == ["failed", "failed"]:
                outcome = "blocked"
        db.execute("""UPDATE jobs SET phase=?, ended=unixepoch(), archived=thread IS NULL
                      WHERE id=? AND ended IS NULL AND thread IS ?""",
                   (outcome, row["id"], row["thread"]))
    return dict(describe(row), state=outcome)


def reconcile(db, state):
    finished, archive, errors = [], [], []
    for row in db.execute("SELECT * FROM jobs WHERE archived=0 ORDER BY id").fetchall():
        thread = row["thread"]
        if not thread:
            if row["ended"] is None and time.time() - row["created"] > START_TIMEOUT:
                finished.append(finish(db, row, "failed"))
            continue
        if row["ended"] is None:
            terminal = runs.terminal(state, thread)
            if not terminal:
                continue
            job = task(row)
            try:
                outcome = row["outcome"] or "failed"
                released = False
                if job.kind == "review":
                    released = release(row, job)
                    if not released and review_completed(row, job):
                        outcome = "completed"
                    elif outcome == "completed":
                        outcome = "failed"
            except inventory.ERRORS as exc:
                errors.append(f"{job.title}: {exc}")
                continue
            if terminal != "idle":
                outcome = terminal
            finished.append(dict(finish(db, row, outcome), released=released))
        meta = state.execute("SELECT archived,is_pinned,name,cwd FROM threads WHERE id=?",
                             (thread,)).fetchone()
        if not meta:
            continue
        archived, pinned, name, cwd = meta
        if archived:
            with db:
                db.execute("UPDATE jobs SET archived=1 WHERE id=?", (row["id"],))
        elif (not pinned and name == task(row).title and cwd == row["cwd"]
              and (row["ended"] is None or runs.terminal(state, thread))):
            archive.append(dict(thread=thread, title=name))
    return dict(status="INCOMPLETE" if errors else "PASS", finished=finished,
                archive=archive, errors=errors)
