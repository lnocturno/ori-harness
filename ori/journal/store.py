"""Shared project findings, immutable descriptions and attributed decisions."""

import json
import re
import sqlite3
import textwrap
import time
from contextlib import contextmanager

from ori.common.task_tree import require
from ori.project import registry as project_registry

DB = "journal.sqlite3"
SCHEMA_VERSION = 1
TITLE_KEY = "trim(title, char(9,10,13,32))"
ASSESSMENTS = ("pending", "accepted", "rejected")
PRIORITIES = ("high", "normal", "low")
SCHEMA = f"""
CREATE TABLE sources (
    id INTEGER PRIMARY KEY, project TEXT NOT NULL, base TEXT,
    source TEXT NOT NULL CHECK (source IN ('audit','manual','mr')),
    kind TEXT NOT NULL, finished REAL NOT NULL, details TEXT NOT NULL,
    reference TEXT, run TEXT, UNIQUE(project, source, reference)
);
CREATE INDEX by_run ON sources(run);
CREATE TABLE findings (
    id INTEGER PRIMARY KEY, origin INTEGER NOT NULL REFERENCES sources,
    path TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
    closed_by INTEGER REFERENCES sources, reason TEXT, project TEXT NOT NULL
);
CREATE TABLE notes (
    finding INTEGER REFERENCES findings, receipt INTEGER NOT NULL REFERENCES sources,
    action TEXT NOT NULL, evidence TEXT NOT NULL,
    priority TEXT CHECK (
        (action='accepted' AND priority IS NOT NULL AND priority IN ('high','normal','low'))
        OR (action<>'accepted' AND priority IS NULL)
    )
);
CREATE INDEX by_finding ON notes (finding);
CREATE INDEX by_receipt ON notes (receipt);
CREATE INDEX by_path ON findings(project, path, {TITLE_KEY});
CREATE INDEX by_origin ON findings(origin);
CREATE TRIGGER preserve_finding
    BEFORE UPDATE OF id,origin,project,path,title,description ON findings
    BEGIN SELECT RAISE(ABORT, 'original findings are immutable'); END;
"""


def directory(state=None):
    return (state or project_registry.state_file().parent) / "journal"


@contextmanager
def connect(root, *, write=False):
    path = root / DB
    if not write and not path.exists():
        yield None
        return
    if write:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if write and not version and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            # sqlite3.executescript would commit the writer lock before creating the tables.
            statement = ""
            for line in SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            path.chmod(0o600)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        else:
            require(version == SCHEMA_VERSION, f"{path}: unsupported journal schema {version}")
        with db:
            yield db
    finally:
        db.close()


def validate_decision(action, priority, reason):
    require(action in ASSESSMENTS and text(reason), "invalid decision or missing reason")
    if action == "accepted":
        require(priority in PRIORITIES, "accepted requires priority high, normal or low")
    else:
        require(priority is None, "only accepted findings have a priority")


def code(number):
    return f"F-{number:04d}"


def provenance(row):
    result = dict(source=row["source"], **json.loads(row["details"]))
    if row["base"]:
        result["base"] = row["base"]
    if row["run"]:
        result["run"] = row["run"]
    return result


def index_entry(item):
    title = textwrap.shorten(item["title"], width=100, placeholder="…")
    entry = dict(id=item["id"], path=item["path"], title=title)
    if item.get("assessment") == "rejected":
        entry["rejected"] = textwrap.shorten(item["assessment_reason"], width=160, placeholder="…")
    return entry


def under(path, roots):
    return any(p == "." or path == p or path.startswith(p + "/") for p in roots)


def select(
    root,
    selectors,
    *,
    project=None,
    closed=False,
    titles_only=False,
    assessment=None,
    priority=None,
    run=None,
    window=None,
    origin=None,
):
    with connect(root) as db:
        if run is not None:
            require(
                db is not None
                and db.execute(
                    "SELECT 1 FROM sources WHERE run=? AND kind IN ('audit','checkpoint')", (run,)
                ).fetchone(),
                "unknown audit or no saved passes",
            )
        assessment = assessment or ("all" if closed else "accepted")
        total = None
        if window and db is not None and not selectors:
            where, args = summary_filters(
                project, closed, run, (), assessment, priority, origin
            )
            source = "FROM findings f"
            if assessment != "all" or priority not in (None, "all"):
                source += LATEST_ASSESSMENT
                args = [*ASSESSMENTS, *args]
            total = db.execute(f"SELECT count(*) {source} WHERE {where}", args).fetchone()[0]
        items = summaries(
            db, project, closed, run, selectors=selectors, assessment=assessment, priority=priority,
            origin=origin, window=window if total is not None else None,
        )
        items = filter_items(items, selectors, db=db, project=project, closed=closed, run=run)
        if window and total is None:
            offset, size = window
            total = len(items)
            items = items[offset:offset + size]
        if items and not titles_only:
            expand(db, items, closed)
        return (total, items) if window else items


def selector(value):
    part = value.rstrip("/")
    return int(part[2:]) if re.fullmatch(r"F-[0-9]+", part) else part


def filter_items(
    items, selectors, *, db=None, project=None, closed=False, run=None, allow_empty=False
):
    """Keep the caller's order, including overlapping paths and global IDs."""
    if not selectors:
        return items

    def matching_items(rows, part):
        if isinstance(part, int):
            item = rows.get(code(part))
            return [item] if item else []
        return [row for row in rows.values() if under(row["path"], [part])]

    by_id = {item["id"]: item for item in items}
    selected = {}
    known = None
    for value in selectors:
        part = selector(value)
        matches = matching_items(by_id, part)
        # A known but ineligible or already resolved selector is a successful no-op.
        if not matches and db is not None:
            if known is None:
                rows = summaries(db, project, closed, run, selectors=selectors)
                if not closed:
                    rows += summaries(db, project, True, selectors=selectors)
                known = {row["id"]: row for row in rows}
            if matching_items(known, part):
                continue
        require(matches or allow_empty, f"no matching findings: {value}")
        selected.update((f["id"], f) for f in matches)
    return list(selected.values())


def findings(root, *, project=None, closed=False, brief=False):
    """Keep the duplicate index small and omit author and model identities."""
    items = select(
        root, (), project=project, closed=closed, titles_only=brief, assessment="all"
    )
    return [index_entry(item) for item in items] if brief else items


def snapshot_details(root, rows, query=None):
    """Only original text is safe to fetch after dispatch. Decisions can change."""
    if not rows:
        return []
    selected = {int(row["id"][2:]): row for row in rows}
    with connect(root) as db:
        require(db is not None, "missing journal")
        records = db.execute(
            """SELECT id, title, description FROM findings
               WHERE id IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(selected)),),
        )
        matches = {}
        for record in records:
            row = selected[record["id"]]
            if query is None:
                row = dict(row, title=record["title"], description=record["description"])
            elif not any(
                query in field.casefold()
                for field in (row["path"], record["title"], record["description"])
            ):
                continue
            matches[record["id"]] = row
        if query is None:
            require(len(matches) == len(selected), "missing original finding")
    return [matches[key] for key in selected if key in matches]


def summary_filters(project, closed, run, selectors, assessment, priority, origin):
    """Keep ID and origin lookups indexable even when the caller also specifies a project."""
    where = ["f.closed_by IS NOT NULL" if closed else "f.closed_by IS NULL"]
    args = []
    if origin:
        where.append("f.origin IN (SELECT id FROM sources WHERE source=?)")
        args.append(origin)
    if run is not None:
        where.append("f.origin IN (SELECT id FROM sources WHERE run=?)")
        args.append(run)
    if project is not None:
        where.append("f.project=?")
        args.append(project)
    if assessment != "all":
        where.append("coalesce(a.action, 'pending')=?")
        args.append(assessment)
    parts = [selector(value) for value in selectors]
    ids = [part for part in parts if isinstance(part, int)]
    if priority == "default":
        # A named finding opts in even when mixed with a wider path selection.
        condition = "a.priority IN ('high','normal')"
        if ids:
            condition += " OR f.id IN (SELECT value FROM json_each(?))"
            args.append(json.dumps(ids))
        where.append(f"({condition})")
    elif priority not in (None, "all"):
        where.append("a.priority=?")
        args.append(priority)
    if selectors:
        paths = [part for part in parts if isinstance(part, str)]
        if "." not in paths:
            terms = []
            if ids:
                terms.append("f.id IN (SELECT value FROM json_each(?))")
                args.append(json.dumps(ids))
            if paths:
                terms.append(
                    "EXISTS (SELECT 1 FROM json_each(?) "
                    "WHERE f.path=value OR instr(f.path, value || '/')=1)"
                )
                args.append(json.dumps(paths))
            where.append("(" + " OR ".join(terms) + ")")
    return " AND ".join(where), args


LATEST_ASSESSMENT = """
    LEFT JOIN notes a ON a.rowid=(
        SELECT max(n.rowid) FROM notes n WHERE n.finding=f.id AND n.action IN (?,?,?)
    )"""


def summaries(
    db, project, closed, run=None, *, selectors=(), assessment="all", priority=None,
    window=None, origin=None,
):
    """Keep full titles and ownership for selection, without loading evidence."""
    result = []
    if db is None:
        return result
    where, args = summary_filters(project, closed, run, selectors, assessment, priority, origin)
    limit = ""
    if window:
        offset, size = window
        limit = " LIMIT ? OFFSET ?"
        args.extend([size, offset])
    rows = db.execute(
        f"""SELECT f.id, f.path, f.title, f.project,
                   (SELECT source FROM sources WHERE id=f.origin) AS source,
                   coalesce(a.action, 'pending') AS assessment, a.evidence AS assessment_reason,
                   a.priority
            FROM findings f {LATEST_ASSESSMENT}
            WHERE {where} ORDER BY f.id{limit}""",
        (*ASSESSMENTS, *args),
    )
    return [summary(row) for row in rows]


def summary(row):
    item = dict(id=code(row["id"]), project=row["project"], path=row["path"],
                title=row["title"], source=row["source"], assessment=row["assessment"])
    if row["assessment_reason"]:
        item["assessment_reason"] = row["assessment_reason"]
    if row["assessment"] == "accepted":
        item["priority"] = row["priority"]
    return item


def expand(db, items, closed):
    """Read evidence in the same snapshot, keeping the caller's selector order."""
    selected = {int(item["id"][2:]): item for item in items}
    ids = json.dumps(list(selected))
    for row in db.execute(
        """SELECT f.*, p.* FROM findings f JOIN sources p ON p.id=f.origin
           WHERE f.id IN (SELECT value FROM json_each(?))""",
        (ids,),
    ):
        item = selected[row["id"]]
        item.update(
            description=row["description"],
            status="closed" if closed else "open",
            notes=[],
            **provenance(row),
        )
        if closed:
            item["reason"] = row["reason"]
    for row in db.execute(
        """SELECT finding, action, evidence, priority, sources.* FROM notes
           JOIN sources ON sources.id=notes.receipt
           WHERE finding IN (SELECT value FROM json_each(?)) ORDER BY finding, notes.rowid""",
        (ids,),
    ):
        item = selected[row["finding"]]
        item["notes"].append(
            dict(
                action=row["action"],
                priority=row["priority"],
                evidence=row["evidence"],
                kind=row["kind"],
                finished=row["finished"],
                **provenance(row),
            )
        )


def note(db, number, receipt, action, evidence, priority=None):
    # A receipt may already contain thousands of unrelated notes.
    db.execute(
        """INSERT INTO notes(finding,receipt,action,evidence,priority)
           SELECT ?,?,?,?,? WHERE NOT EXISTS (
               SELECT 1 FROM notes INDEXED BY by_finding
               WHERE finding=? AND receipt=? AND action=? AND evidence=?)""",
        (number, receipt, action, evidence, priority, number, receipt, action, evidence),
    )


def matching(db, project, path, title, description, receipt=None):
    """Ignore transport whitespace without changing stored Markdown or code indentation."""
    rows = db.execute(
        f"""SELECT f.id, f.closed_by, f.description, n.finding FROM findings f
           LEFT JOIN notes n INDEXED BY by_finding
           ON n.finding=f.id AND n.receipt=? AND n.action='found'
           WHERE f.project=? AND f.path=? AND {TITLE_KEY}=?
           ORDER BY n.finding IS NOT NULL DESC""",
        (receipt, project, path, title.strip(" \t\r\n")),
    )

    def body(value):
        return value.replace("\r\n", "\n").rstrip(" \t\r\n")

    expected = body(description)
    return [row for row in rows if body(row["description"]) == expected]


def insert(db, project, origin, item):
    return db.execute(
        """INSERT INTO findings (origin,project,path,title,description)
           VALUES (?,?,?,?,?)""",
        (origin, project, item["path"], item["title"], item["description"]),
    ).lastrowid


def close(db, versions, project, receipt, closures, current):
    status = {}
    for identity, why in closures.items():
        if not current:
            status[identity] = "base-changed"
            continue
        number = int(identity[2:])
        version = versions.get(identity)
        # A close followed by a reopen also changes the original note count.
        changed = db.execute(
            """UPDATE findings SET closed_by=?, reason=?
               WHERE id=? AND project=? AND closed_by IS NULL
               AND ?=(SELECT count(*) FROM notes WHERE finding=?)""",
            (receipt, why, number, project, version, number),
        )
        if changed.rowcount:
            note(db, number, receipt, "close", why)
            status[identity] = "close"
        else:
            status[identity] = "finding-changed"
    return status


def priority_counts(accepted):
    counts = dict.fromkeys(PRIORITIES, 0)
    for item in accepted:
        counts[item["priority"]] += 1
    return counts


def reopen(root, identity, *, project=None):
    with connect(root, write=True) as db:
        number = int(identity[2:])
        row = db.execute(
            """SELECT project,path,title,description FROM findings
               WHERE id=? AND closed_by IS NOT NULL""",
            (number,),
        ).fetchone()
        require(
            row and (not project or row["project"] == project),
            "no such closed finding",
        )
        for duplicate in matching(db, *row):
            if duplicate["closed_by"] is None:
                return dict(id=code(duplicate["id"]), state="open", already_open=True)
        db.execute("UPDATE findings SET closed_by=NULL, reason=NULL WHERE id=?", (number,))
        note(db, number, receipt(db, row["project"], None, "decision"), "reopen", "")
    return dict(id=code(number), state="open")


def text(value):
    return isinstance(value, str) and value.strip() and "\0" not in value


def validate_finding(item, files):
    require(isinstance(item, dict) and "id" not in item, "report only new findings")
    require(text(item.get("path")) and item["path"] in files, "expected a tracked finding path")
    require(isinstance(item.get("evidence", ""), str), "expected text evidence")
    require(
        text(item.get("title"))
        and len(item["title"].splitlines()) == 1
        and text(item.get("description")),
        "expected a one-line title and Markdown description",
    )


def thread_key(mr):
    return json.dumps([mr["mr"], mr["thread"]])


def receipt(db, project, base, kind, *, mr=None):
    """Credit a direct operation to a person or a specific review thread."""
    # Only the first observation binds the thread to a finding.
    reference = thread_key(mr) if mr and kind == "add" else None
    return db.execute(
        """INSERT INTO sources(project,base,source,kind,finished,details,reference)
           VALUES (?,?,?,?,?,?,?)""",
        (project, base, "mr" if mr else "manual", kind, time.time(),
         json.dumps(mr or {}), reference),
    ).lastrowid


def recheck_thread(db, project, number, base, mr, reason):
    """Keep one observation per verified head and base on the original finding."""
    result = saved(db, number, created=False)
    if result["state"] != "open" or result["assessment"] != "accepted":
        return result
    observations = db.execute(
        """SELECT details FROM notes JOIN sources ON receipt=sources.id
           WHERE finding=? AND action='found' AND source='mr' AND base=?""",
        (number, base),
    )
    if not any(json.loads(row["details"]) == mr for row in observations):
        origin = receipt(db, project, base, "recheck", mr=mr)
        note(db, number, origin, "found", reason)
    return result


def add(root, project, base, item, priority, reason, *, mr=None):
    """Save an approved issue once. A duplicate never overrides an existing decision."""
    validate_decision("accepted", priority, reason)
    with connect(root, write=True) as db:
        if mr:
            prior = db.execute(
                """SELECT finding FROM notes JOIN sources ON receipt=sources.id
                   WHERE project=? AND source='mr' AND reference=? AND action='found'""",
                (project, thread_key(mr)),
            ).fetchone()
            if prior:
                return recheck_thread(db, project, prior["finding"], base, mr, reason)
        matches = matching(db, project, item["path"], item["title"], item["description"])
        duplicate = next((row for row in matches if row["closed_by"] is None), None)
        if duplicate and not mr:
            return saved(db, duplicate["id"], created=False)
        origin = receipt(db, project, base, "add", mr=mr)
        if duplicate:
            number = duplicate["id"]
            note(db, number, origin, "found", reason)
        else:
            number = insert(db, project, origin, item)
            note(db, number, origin, "found", "")
            note(db, number, origin, "accepted", reason, priority)
        return saved(db, number, created=not duplicate)


def saved(db, number, *, created):
    row = db.execute(
        f"""SELECT f.project, s.base, f.closed_by, coalesce(a.action, 'pending') AS assessment,
                   a.priority FROM findings f JOIN sources s ON s.id=f.origin
            {LATEST_ASSESSMENT} WHERE f.id=?""",
        (*ASSESSMENTS, number),
    ).fetchone()
    return dict(id=code(number), project=row["project"], base=row["base"], created=created,
                state="closed" if row["closed_by"] else "open",
                assessment=row["assessment"], priority=row["priority"])


def decide(root, identity, action, reason, *, priority=None, project=None):
    """Apply one explicit manual decision without a synthetic audit assignment."""
    if action == "close":
        require(text(reason), "explain the resolution")
    else:
        validate_decision(action, priority, reason)
    with connect(root, write=True) as db:
        number = int(identity[2:])
        row = db.execute(
            "SELECT project FROM findings WHERE id=? AND closed_by IS NULL", (number,),
        ).fetchone()
        require(row and (project is None or row["project"] == project), "no such open finding")
        origin = receipt(db, row["project"], None, "decision")
        if action == "close":
            db.execute("UPDATE findings SET closed_by=?, reason=? WHERE id=?",
                       (origin, reason, number))
        note(db, number, origin, action, reason, priority)
    return dict(id=code(number), action=action)
