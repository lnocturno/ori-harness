"""Create the local MR journal. Only the versioned schema is supported."""

import fcntl
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path

from ori.mr.model import digest, older
from ori.mr.review.passes import completeness

SCHEMA = 7


def state_file():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state.resolve() / "ori-mr-monitor/reviews.sqlite3"


def task_root(parent):
    return parent / "review-tasks"


@contextmanager
def reader(path=None):
    """Read one consistent view without replaying observations or acquiring MR locks."""
    path = (path or state_file()).resolve()
    target = path.as_uri() + "?mode=ro" if path.exists() else ":memory:"
    with closing(sqlite3.connect(target, uri=True)) as db:
        initialize(db)
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        yield db


def initialize(db):
    if db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA:
            return
        if version:
            raise ValueError(f"unsupported MR journal version {version}")
        create_tables(db)
        db.execute(f"PRAGMA user_version={SCHEMA}")


def create_tables(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
        raise ValueError("unversioned MR journal; keep it separate from the current journal")
    schema = """
    CREATE TABLE initialized (scope TEXT PRIMARY KEY);
    CREATE TABLE checkpoints (
        scope TEXT, iid INTEGER, kind TEXT, version TEXT, PRIMARY KEY (scope, iid)
    );
    CREATE TABLE agent_threads (
        scope TEXT, iid INTEGER, discussion TEXT, root_note NOT NULL,
        PRIMARY KEY (scope, iid, discussion)
    );
    CREATE TABLE thread_reviews (
        scope TEXT, iid INTEGER, discussion TEXT, fingerprint TEXT, seen_at TEXT,
        verdict TEXT, initial_root INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (scope, iid, discussion)
    );
    CREATE TABLE claims (
        scope TEXT, iid INTEGER, token TEXT, expires INTEGER, plan TEXT NOT NULL,
        PRIMARY KEY (scope, iid)
    );
    CREATE TABLE review_samples (
        id INTEGER PRIMARY KEY, scope TEXT, iid INTEGER, version TEXT, base TEXT, head TEXT,
        action TEXT, kind TEXT, planned INTEGER, finished INTEGER, files INTEGER, reports TEXT
    );
    CREATE TABLE finding_stats (
        marker TEXT PRIMARY KEY, sample INTEGER, priority TEXT, blocker INTEGER,
        attribution TEXT, test INTEGER, prepared INTEGER DEFAULT (unixepoch()),
        roles TEXT, carried TEXT, verdict TEXT
    ) WITHOUT ROWID;
    CREATE TABLE review_entries (
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL, iid INTEGER NOT NULL,
        sample INTEGER NOT NULL, role TEXT NOT NULL, worker TEXT, agent TEXT,
        finding TEXT NOT NULL, created INTEGER DEFAULT (unixepoch())
    );
    CREATE INDEX by_request ON review_entries(scope,iid);
    CREATE TABLE review_decisions (
        entry INTEGER, sample INTEGER, name TEXT, decision TEXT, marker TEXT UNIQUE,
        PRIMARY KEY (entry,sample), UNIQUE(sample,name)
    );
    CREATE TABLE review_access (
        access TEXT PRIMARY KEY, scope TEXT, iid INTEGER, token TEXT, role TEXT,
        sample INTEGER, snapshot TEXT, UNIQUE(token, role)
    );
    CREATE TABLE finding_publications (
        scope TEXT, iid INTEGER, revision TEXT, identity TEXT, payload TEXT, marker TEXT,
        discussion TEXT, root_note, discarded INTEGER DEFAULT 0,
        PRIMARY KEY (scope, iid, revision, identity), UNIQUE(marker)
    );
    CREATE TABLE followups (
        scope TEXT, iid INTEGER, revision TEXT, threads TEXT, note_id,
        PRIMARY KEY (scope, iid, revision)
    );
    """
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)


def mr_write(operation):
    """Serialize writes and ownership changes for one MR across forge requests."""
    @wraps(operation)
    def run(self, iid, *args, skip_locked=False, **kwargs):
        if self.state.lock_dir is None:  # Private in-memory journal.
            return operation(self, iid, *args, **kwargs)
        self.state.lock_dir.mkdir(exist_ok=True)
        with (self.state.lock_dir / digest([self.scope, iid])).open("a") as guard:
            if skip_locked:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None
            else:
                fcntl.flock(guard, fcntl.LOCK_EX)
            return operation(self, iid, *args, **kwargs)
    return run


def full_review_roles(checkpoint):
    """Keep the initial file checks separate from the current assignments."""
    if checkpoint["reviewed_from"] is not None:
        return checkpoint.get("full_review_roles", [])
    passes = checkpoint["passes"] or {}
    return [role for role in passes.get("required", ())
            if role in passes["results"] and role != "threads"]


class ReviewJournal:
    """Persist plans and checkpoints for one forge account and project."""

    def __init__(self, db, scope):
        self.db = db
        self.scope = scope
        path = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        self.path = Path(path) if path else None
        self.lock_dir = Path(path + ".locks") if path else None
        initialize(db)

    def current_claim(self, iid):
        row = self.db.execute(
            "SELECT expires, plan FROM claims WHERE scope=? AND iid=?", (self.scope, iid)
        ).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def checkpoint(self, iid):
        row = self.db.execute(
            "SELECT kind, version FROM checkpoints WHERE scope=? AND iid=?", (self.scope, iid)
        ).fetchone()
        if not row:
            return None
        data = dict(kind=row[0], **json.loads(row[1]))
        if data["kind"] == "reviewed":
            data["completeness"] = completeness(data["passes"])
        return data

    def reviewed_revisions(self, iid):
        # Completion upserts one receipt per revision, including reviews with findings.
        return self.db.execute(
            "SELECT count(*) FROM followups WHERE scope=? AND iid=?", (self.scope, iid)
        ).fetchone()[0]

    def save(self, item, kind, reviewed_from=None, passes=None):
        # The writer owns the transaction. An initial scan may only fill missing rows.
        previous = self.checkpoint(item["iid"])
        if previous and (kind != "reviewed" or older(item, previous)):
            return False
        data = dict(version=item["version"], reviewed_from=reviewed_from, passes=passes)
        if reviewed_from is not None and previous:
            data["full_review_roles"] = full_review_roles(previous)
        if kind == "reviewed":
            # Keep comparing against the last accepted Series, even after several
            # revisions that finished on Threads alone.
            data["series_base"] = (passes or {}).get("series_base")
            series = (passes or {}).get("results", {}).get("series")
            if series and not series["coverage"].get("skipped"):
                data["series_base"] = item["version"]
            if passes and "initial_roles" in passes:
                data["full_review_roles"] = passes["initial_roles"]
            data["reviewed_at"] = time.time()
        if "order" in item:
            data["order"] = item["order"]
        self.db.execute(
            "INSERT OR REPLACE INTO checkpoints VALUES (?, ?, ?, ?)",
            (self.scope, item["iid"], kind, json.dumps(data)),
        )
        return True

    def record_report(self, iid, version, note_id):
        """An intentionally absent report is different from an interrupted publication."""
        if note_id is None:
            self.db.execute(
                """UPDATE checkpoints
                   SET version=json_set(version, '$.report_omitted', json('true'))
                   WHERE scope=? AND iid=?""", (self.scope, iid),
            )
        else:
            self.db.execute(
                """UPDATE followups SET note_id=?
                   WHERE scope=? AND iid=? AND revision=?""",
                (note_id, self.scope, iid, digest(version)),
            )

    def receipt(self, iid, version, worker):
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_receipts'"
        ).fetchone():
            return False
        row = self.db.execute(
            """SELECT summary FROM review_receipts
               WHERE scope=? AND iid=? AND version=? AND worker=?""",
            (self.scope, iid, version, worker),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def finish_claim(self, iid, token, plan, threads_at, summary):
        # The completion note, when required, has already been confirmed. Commit
        # the worker receipt and removal of this exact claim together.
        deleted = self.db.execute(
            "DELETE FROM claims WHERE scope=? AND iid=? AND token=?", (self.scope, iid, token)
        )
        if not deleted.rowcount:
            raise ValueError("review claim changed during completion")
        if plan.get("worker"):
            self.db.execute("""CREATE TABLE IF NOT EXISTS review_receipts (
                scope TEXT, iid INTEGER, worker TEXT, version TEXT, summary TEXT, threads_at TEXT,
                PRIMARY KEY (scope, iid, worker, version)
            )""")
            self.db.execute(
                "INSERT OR REPLACE INTO review_receipts VALUES (?,?,?,?,?,?)",
                (self.scope, iid, plan["worker"], plan["version"]["id"],
                 json.dumps(summary), threads_at),
            )

    def save_plan(self, iid, token, plan):
        self.db.execute(
            "UPDATE claims SET plan=? WHERE scope=? AND iid=? AND token=?",
            (json.dumps(plan), self.scope, iid, token),
        )
