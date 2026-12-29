"""A private snapshot for one assessor or editor, indexed by finding ID."""

import json
import sqlite3
from contextlib import closing

from ori.common.task_tree import require
from ori.journal import query
from ori.journal import store as journal


def path(folder):
    return folder / "observations" / "selection.sqlite3"


def create(folder, items, *, references=(), discussions=(), primaries=()):
    """Write once before dispatch. Executors need only the local selection."""
    target = path(folder)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(target)) as db, db:
        db.execute(
            """CREATE TABLE items (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, data TEXT NOT NULL,
                saved INTEGER UNIQUE,
                assessment TEXT, reason TEXT, priority TEXT,
                duplicate_of TEXT REFERENCES items(id), attribution TEXT, evidence TEXT,
                discussion TEXT, attempt TEXT, assigned INTEGER NOT NULL DEFAULT 1,
                confirmed_reference INTEGER NOT NULL DEFAULT 0
            )"""
        )
        db.executemany(
            "INSERT INTO items(id,path,data) VALUES(?,?,?)",
            ((r["id"], r["path"], json.dumps(r, ensure_ascii=False)) for r in items),
        )
        db.executemany(
            "INSERT INTO items(id,path,data,assigned,confirmed_reference) VALUES(?,?,?,0,?)",
            ((r["id"], r["path"], json.dumps(r, ensure_ascii=False), r["id"] in primaries)
             for r in references),
        )
        db.execute("CREATE INDEX unfinished ON items(assessment)")
        db.execute("""CREATE TABLE item_paths AS
                      SELECT id AS item, path AS name FROM items
                      UNION
                      SELECT items.id, json_extract(obs.value,'$.path')
                      FROM items, json_each(items.data,'$.observations') AS obs""")
        db.execute("CREATE INDEX item_paths_by_id ON item_paths(item)")
        db.execute("CREATE TABLE discussions (id TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO discussions VALUES (?)", ((tid,) for tid in discussions))


def connect(folder, mode="ro"):
    return closing(sqlite3.connect(path(folder).as_uri() + "?mode=" + mode, uri=True))


def page(folder, selectors, remaining, offset, size):
    """Read only the requested descriptions, preserving selection and selector order."""
    where = " WHERE assigned AND assessment IS NULL" if remaining else ""
    with connect(folder) as db:
        db.execute("BEGIN")
        if not selectors:
            total = db.execute("SELECT count(*) FROM items" + where).fetchone()[0]
            rows = db.execute(
                "SELECT data FROM items" + where + " ORDER BY rowid LIMIT ? OFFSET ?",
                (size, offset),
            )
            return total, [json.loads(row[0]) for row in rows]

        params = ()
        if all(journal.ID.fullmatch(v) for v in selectors):
            where += " AND " if remaining else " WHERE "
            where += "id IN (SELECT value FROM json_each(?))"
            params = (json.dumps(selectors),)
        entries = db.execute(
            "SELECT id,name FROM items JOIN item_paths ON item=id" + where
            + " ORDER BY items.rowid", params,
        )
        items = query.filter_items([dict(id=k, path=p) for k, p in entries], selectors)
        result = [
            json.loads(db.execute("SELECT data FROM items WHERE id=?", (item["id"],)).fetchone()[0])
            for item in items[offset:offset + size]
        ]
        return len(items), result


def validate(action, priority, reason, other, attribution, evidence, discussion, *, review):
    journal.validate_decision(action, priority, reason, other, triage=not review)
    if review:
        require(priority is None, "review assessments do not create tracked findings")
        require(action == "pending" or journal.text(evidence), "provide pinned evidence")
        if action == "confirmed":
            require(attribution in ("introduced", "worsened", "preexisting", "unrelated"),
                    "attribute the confirmed defect against the pinned base")
            require(discussion is None or journal.text(discussion), "invalid discussion ID")
        else:
            require(attribution is None and discussion is None,
                    "only confirmations take attribution or an existing discussion")


def assess(folder, rows, attempt, *, review=False, discussion=None):
    require(rows, "expected assessment decisions")
    with connect(folder, "rw") as db, db:
        for identity, action, priority, reason, other, attribution, evidence in rows:
            if other:
                target = db.execute(
                    "SELECT assigned AND assessment='confirmed', confirmed_reference "
                    "FROM items WHERE id=?", (other,)
                ).fetchone()
                require(other != identity and target, "expected another assigned observation")
                if review:
                    require(any(target), "duplicate requires a confirmed primary reference")
            validate(action, priority, reason, other, attribution, evidence, discussion,
                     review=review)
            if review and discussion is not None:
                row = db.execute("SELECT 1 FROM discussions WHERE id=?", (discussion,)).fetchone()
                require(row, "unknown discussion ID")
            changed = db.execute(
                """UPDATE items SET saved=(SELECT coalesce(max(saved),0)+1 FROM items),
                          assessment=?, priority=?, reason=?,
                          duplicate_of=?, attribution=?, evidence=?, discussion=?, attempt=?
                   WHERE id=? AND assigned AND assessment IS NULL""",
                (action, priority, reason, other, attribution, evidence, discussion,
                 attempt, identity),
            )
            require(changed.rowcount, f"{identity} outside selection or already assessed")
    return dict(saved=len(rows))


def decisions(folder, plan, *, review=False):
    """Only import valid decisions for the IDs pinned by the controller."""
    with connect(folder) as db:
        rows = db.execute(
            """SELECT id,assessment,priority,reason,duplicate_of,attribution,evidence,
                      discussion,attempt
               FROM items WHERE assessment IS NOT NULL ORDER BY saved"""
        )
        result = []
        for row in rows:
            key, action, priority, reason, other, attribution, evidence, discussion, attempt = row
            require(not other or other in plan["versions"] or other in plan.get("references", ()),
                    "invalid duplicate reference")
            require(key in plan["versions"], "invalid assessment checkpoint")
            validate(action, priority, reason, other, attribution, evidence, discussion,
                     review=review)
            result.append(dict(id=key, assessment=action, priority=priority, reason=reason,
                               duplicate_of=other, attribution=attribution, evidence=evidence,
                               attempt=attempt))
            if review and discussion is not None:
                require(discussion in plan["discussions"], "unknown discussion")
                result[-1]["discussion"] = discussion
        return result


def progress(folder):
    with connect(folder) as db:
        return dict(db.execute("SELECT assessment,count(*) FROM items GROUP BY assessment"))
