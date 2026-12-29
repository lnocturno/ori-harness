"""One task per request and role, one pinned assignment per attempt."""

import json
import sqlite3
from contextlib import closing, contextmanager

from ori.storage import paths

from . import plan


def path():
    return paths.state() / "dispatcher.sqlite3"


@contextmanager
def ledger(*, preview=False):
    target = path()
    if preview and not target.exists():
        target = ":memory:"
    elif not preview:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(target, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS rounds (
                id INTEGER PRIMARY KEY, created INTEGER DEFAULT (unixepoch()), snapshot TEXT,
                report TEXT
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY, project TEXT NOT NULL, scope TEXT NOT NULL,
                kind TEXT, iid INTEGER, spec TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','DONE')),
                queued INTEGER NOT NULL, visible INTEGER DEFAULT 1, tries INTEGER DEFAULT 0,
                reason TEXT, UNIQUE(project,scope,kind,iid)
            );
            CREATE TABLE IF NOT EXISTS waits (
                project TEXT NOT NULL, task_key TEXT, iid INTEGER, dependency TEXT,
                since INTEGER NOT NULL,
                PRIMARY KEY(project,task_key,iid,dependency)
            );
            CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY, task INTEGER NOT NULL, round INTEGER NOT NULL,
                number INTEGER NOT NULL, spec TEXT NOT NULL, cwd TEXT NOT NULL,
                created INTEGER DEFAULT (unixepoch()), thread TEXT UNIQUE, started INTEGER,
                ended INTEGER, reason TEXT, archived INTEGER DEFAULT 0, UNIQUE(task,number)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS running ON attempts(task) WHERE ended IS NULL;
            CREATE INDEX IF NOT EXISTS cleanup ON attempts(archived,id);
            CREATE TABLE IF NOT EXISTS review_runs (
                attempt INTEGER PRIMARY KEY, turns TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS author_work (
                job INTEGER, iid INTEGER, pin TEXT NOT NULL, result TEXT, sha TEXT, reason TEXT,
                PRIMARY KEY(job, iid)
            );
        """)
        yield db


def task(row):
    return plan.Task(**json.loads(row["spec"]))


def active(db):
    return db.execute("SELECT * FROM attempts WHERE ended IS NULL ORDER BY id").fetchall()


def pending(db):
    # A retried review keeps its task ID but joins behind this round's new work.
    return db.execute("""SELECT * FROM tasks WHERE state='PENDING' AND visible
                         ORDER BY queued, kind='review' AND reason IS NOT NULL, id""").fetchall()


def describe(job):
    return dict(title=job.title, kind=job.kind, project=job.project, iid=job.iid,
                url=job.url, head=job.head)


def attempt(row):
    return dict(describe(task(row)), id=row["id"], task=row["task"], number=row["number"],
                thread=row["thread"], reason=row["reason"])


def waiting(db):
    return [dict(describe(task(row)), task=row["id"], number=row["tries"], reason=row["reason"])
            for row in pending(db)]
