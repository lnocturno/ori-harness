"""Create the local MR journal. Only the versioned schema is supported."""

import fcntl
import json
from functools import wraps
from pathlib import Path

from mr_contract import digest, older

SCHEMA = 4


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
    CREATE TABLE reported_missing_threads (
        scope TEXT, iid INTEGER, discussion TEXT, PRIMARY KEY (scope, iid, discussion)
    );
    CREATE TABLE claims (
        scope TEXT, iid INTEGER, token TEXT, expires INTEGER, plan TEXT NOT NULL,
        PRIMARY KEY (scope, iid)
    );
    CREATE TABLE policy_stops (
        scope TEXT, iid INTEGER, revision TEXT, plan TEXT NOT NULL,
        blocked INTEGER NOT NULL DEFAULT 1, notified INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (scope, iid, revision)
    );
    CREATE TABLE finding_publications (
        scope TEXT, iid INTEGER, revision TEXT, payload TEXT, marker TEXT,
        discussion TEXT, root_note, discarded INTEGER DEFAULT 0,
        PRIMARY KEY (scope, iid, revision, payload), UNIQUE(marker)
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
        if self.lock_dir is None:  # Private in-memory journal.
            return operation(self, iid, *args, **kwargs)
        self.lock_dir.mkdir(exist_ok=True)
        with (self.lock_dir / digest([self.scope, iid])).open("a") as guard:
            if skip_locked:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None
            else:
                fcntl.flock(guard, fcntl.LOCK_EX)
            return operation(self, iid, *args, **kwargs)
    return run


class ReviewJournal:
    """Persist plans and checkpoints for one forge account and project."""

    def __init__(self, db, scope):
        self.db = db
        self.scope = scope
        path = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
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
        return dict(kind=row[0], **json.loads(row[1]))

    def save(self, item, kind, reviewed_from=None, passes=None):
        # The writer owns the transaction. An initial scan may only fill missing rows.
        previous = self.checkpoint(item["iid"])
        if previous and (kind != "reviewed" or older(item, previous)):
            return False
        data = dict(version=item["version"], reviewed_from=reviewed_from, passes=passes)
        if "order" in item:
            data["order"] = item["order"]
        self.db.execute(
            "INSERT OR REPLACE INTO checkpoints VALUES (?, ?, ?, ?)",
            (self.scope, item["iid"], kind, json.dumps(data)),
        )
        return True

    def save_plan(self, iid, token, plan):
        self.db.execute(
            "UPDATE claims SET plan=? WHERE scope=? AND iid=? AND token=?",
            (json.dumps(plan), self.scope, iid, token),
        )
        stopped_roles = plan.get("blocked_roles") or plan.get("previously_blocked_roles")
        if stopped_roles:
            self.db.execute(
                "UPDATE policy_stops SET plan=? WHERE scope=? AND iid=? AND revision=?",
                (json.dumps(dict(plan, blocked_roles=stopped_roles)), self.scope, iid,
                 digest(plan["version"])),
            )

    @mr_write
    def release(self, iid, token):
        with self.db:
            result = self.db.execute(
                "UPDATE claims SET token=NULL, expires=0 WHERE scope=? AND iid=? AND token=?",
                (self.scope, iid, token),
            )
        return {"released": bool(result.rowcount)}
