"""Keep project journals separate and serialize writes to the same forge request."""

import fcntl
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path

from ori.common.git import CheckError
from ori.journal import database
from ori.mr.model import LINEAGE, digest, older
from ori.mr.review.passes import completeness, coverage_for
from ori.mr.review.plan import role_of
from ori.storage import paths


def writer(project):
    """Only per-request locks may span remote calls. Each local update commits separately."""
    return database.session(project, write=True, create=True)


@contextmanager
def reader(project):
    """Read a consistent view without creating a project directory or any locks."""
    with database.connect(project) as db:
        if db is not None:
            db.row_factory = None
            yield db
            return
    with closing(sqlite3.connect(":memory:")) as db:
        with db:
            database.initialize(db, project)
        db.execute("PRAGMA query_only = ON")
        yield db


def mr_write(operation):
    """Serialize writes and ownership changes for one MR across forge requests."""
    @wraps(operation)
    def run(self, iid, *args, skip_locked=False, **kwargs):
        if self.state.lock_dir is None:  # Private in-memory journal.
            return operation(self, iid, *args, **kwargs)
        self.state.lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state.lock_dir.is_symlink():
            raise ValueError("refusing linked MR lock directory")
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


def review_leases(errors):
    """Include manual reviews even when their project's forge scan failed."""
    now = time.time()
    for folder in paths.projects():
        try:
            with database.connect(folder.name) as db:
                if db is not None:
                    for scope, iid in db.execute(
                        "SELECT scope,iid FROM claims WHERE expires>?", (now,)
                    ):
                        yield folder.name, scope, iid
        except (CheckError, OSError, sqlite3.Error, ValueError) as exc:
            errors.append(f"{folder.name}: cannot read review leases: {exc}")


def full_review_roles(checkpoint):
    """Keep the initial file checks separate from the current assignments."""
    if checkpoint["reviewed_from"] is not None:
        return checkpoint.get("full_review_roles", [])
    passes = checkpoint["passes"] or {}
    return list(dict.fromkeys(role_of(slot) for slot in passes.get("required", ())
                              if slot in passes["results"] and role_of(slot) != "threads"))


class ReviewJournal:
    """Persist plans and checkpoints for one forge account and project."""

    def __init__(self, db, scope):
        self.db = db
        self.scope = scope
        path = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        self.directory = Path(path).parent if path else None
        self.lock_dir = paths.state() / "mr-locks" if path else None

    def current_claim(self, iid):
        row = self.db.execute(
            "SELECT expires, plan FROM claims WHERE scope=? AND iid=?", (self.scope, iid)
        ).fetchone()
        if not row:
            return None
        try:
            plan = json.loads(row[1])
            if (plan["action"] not in ("full_review", "incremental_review", "follow_up")
                    or "worker" not in plan or not isinstance(plan["started_at"], (int, float))
                    or not all(plan["version"][k] for k in (*LINEAGE, "id", "base", "head"))):
                raise ValueError("incomplete plan")
            if "passes" in plan:
                passes = plan["passes"]
                if (not isinstance(passes, dict) or not isinstance(passes.get("results"), dict)
                        or not isinstance(passes.get("required"), list)
                        or not all(isinstance(role, str) for role in passes["required"])
                        or not isinstance(passes.get("interruptions", {}), dict)):
                    raise ValueError("invalid review passes")
        except (ValueError, KeyError, TypeError) as exc:
            raise CheckError(f"invalid review claim for request {iid}: {exc}") from exc
        return row[0], plan

    def active_elsewhere(self, iid):
        """Another project can hold the same remote review between MR writes."""
        for folder in paths.projects():
            if folder == self.directory:
                continue
            with database.connect(folder.name) as db:
                if db is not None and db.execute(
                    "SELECT 1 FROM claims WHERE scope=? AND iid=? AND expires>?",
                    (self.scope, iid, time.time()),
                ).fetchone():
                    return True
        return False

    def checkpoint(self, iid):
        row = self.db.execute(
            "SELECT kind, version FROM checkpoints WHERE scope=? AND iid=?", (self.scope, iid)
        ).fetchone()
        if not row:
            return None
        try:
            data = dict(kind=row[0], **json.loads(row[1]))
            if not all(data["version"][key] for key in (*LINEAGE, "id", "base", "head")):
                raise ValueError("incomplete revision")
            if data["kind"] == "reviewed":
                if "reviewed_from" not in data:
                    raise ValueError("missing reviewed_from")
                data["completeness"] = completeness(data["passes"])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise CheckError(f"invalid review checkpoint for request {iid}: {exc}") from exc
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
            series = coverage_for(passes, role="series")
            if (series and not series["unreviewed"]
                    and all(s in passes["results"] for s in passes["required"]
                            if role_of(s) == "series")):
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
