"""A private snapshot for one assessor or editor, indexed by finding ID."""

import json
import sqlite3
from contextlib import closing

from ori.common.task_tree import require
from ori.journal import store as journal


def path(folder):
    return folder / "observations" / "selection.sqlite3"


def create(folder, items):
    """Write once before dispatch. The shared journal stays read-only for executors."""
    target = path(folder)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(target)) as db, db:
        db.execute(
            """CREATE TABLE items (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, data TEXT NOT NULL,
                assessment TEXT, reason TEXT, priority TEXT
            )"""
        )
        db.executemany(
            "INSERT INTO items(id,path,data) VALUES(?,?,?)",
            ((r["id"], r["path"], json.dumps(r, ensure_ascii=False)) for r in items),
        )
        db.execute("CREATE INDEX unfinished ON items(assessment)")


def connect(folder, mode="ro"):
    return closing(sqlite3.connect(path(folder).as_uri() + "?mode=" + mode, uri=True))


def supports_assessment(folder):
    if not path(folder).is_file():
        return False
    with connect(folder) as db:
        return any(row[1] == "priority" for row in db.execute("PRAGMA table_info(items)"))


def page(folder, selectors, remaining, offset, size):
    """Read only the requested descriptions, preserving selection and selector order."""
    where = " WHERE assessment IS NULL" if remaining else ""
    with connect(folder) as db:
        db.execute("BEGIN")
        if not selectors:
            total = db.execute("SELECT count(*) FROM items" + where).fetchone()[0]
            rows = db.execute(
                "SELECT data FROM items" + where + " ORDER BY rowid LIMIT ? OFFSET ?",
                (size, offset),
            )
            return total, [json.loads(row[0]) for row in rows]

        parts = [journal.selector(s) for s in selectors]
        params = ()
        if all(isinstance(p, int) for p in parts):
            where += " AND " if remaining else " WHERE "
            where += "id IN (SELECT value FROM json_each(?))"
            params = (json.dumps([journal.code(p) for p in parts]),)
        entries = db.execute("SELECT id,path FROM items" + where + " ORDER BY rowid", params)
        items = journal.filter_items([dict(id=k, path=p) for k, p in entries], selectors)
        result = [
            json.loads(db.execute("SELECT data FROM items WHERE id=?", (item["id"],)).fetchone()[0])
            for item in items[offset:offset + size]
        ]
        return len(items), result


def assess(folder, rows):
    require(rows, "expected assessment decisions")
    with connect(folder, "rw") as db, db:
        for identity, action, priority, reason in rows:
            journal.validate_decision(action, priority, reason)
            changed = db.execute(
                """UPDATE items SET assessment=?, priority=?, reason=?
                   WHERE id=? AND assessment IS NULL""",
                (action, priority, reason, identity),
            )
            require(changed.rowcount, f"{identity} outside selection or already assessed")
    return dict(saved=len(rows))


def decisions(folder, plan):
    """Only import valid decisions for the IDs pinned by the controller."""
    with connect(folder) as db:
        rows = db.execute(
            "SELECT id,assessment,priority,reason FROM items WHERE assessment IS NOT NULL"
        )
        result = []
        for key, action, priority, reason in rows:
            require(key in plan["versions"], "invalid assessment checkpoint")
            journal.validate_decision(action, priority, reason)
            result.append(dict(id=key, assessment=action, priority=priority, reason=reason))
        return result


def progress(folder):
    with connect(folder) as db:
        return dict(db.execute("SELECT assessment,count(*) FROM items GROUP BY assessment"))
