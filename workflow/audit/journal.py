"""One local audit journal with project ownership and immutable finding descriptions."""

import json
import re
import sqlite3
import textwrap
import time
from contextlib import contextmanager

from task_tree import require

DB = "journal.sqlite3"
SCHEMA_VERSION = 5
TITLE_KEY = "trim(title, char(9,10,13,32))"
ASSESSMENTS = ("pending", "accepted", "rejected")
PRIORITIES = ("high", "normal", "low")
SCHEMA = f"""
CREATE TABLE audit_briefs (
    run TEXT PRIMARY KEY, brief TEXT NOT NULL
);
CREATE TABLE passes (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, batch INTEGER NOT NULL,
    executor TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL,
    base TEXT NOT NULL, kind TEXT NOT NULL,
    finished REAL NOT NULL, report TEXT NOT NULL, context TEXT,
    project TEXT NOT NULL, UNIQUE (run, batch, executor)
);
CREATE TABLE findings (
    id INTEGER PRIMARY KEY, origin INTEGER REFERENCES passes,
    path TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
    closed_by INTEGER REFERENCES passes, reason TEXT, project TEXT NOT NULL
);
CREATE TABLE notes (
    finding INTEGER REFERENCES findings, pass INTEGER REFERENCES passes,
    action TEXT NOT NULL, evidence TEXT NOT NULL,
    priority TEXT CHECK (
        (action='accepted' AND priority IS NOT NULL AND priority IN ('high','normal','low'))
        OR (action<>'accepted' AND priority IS NULL)
    )
);
CREATE INDEX by_finding ON notes (finding);
CREATE INDEX by_pass ON notes (pass);
CREATE INDEX by_path ON findings(project, path, {TITLE_KEY});
CREATE INDEX by_origin ON findings(origin);
CREATE TRIGGER preserve_finding
    BEFORE UPDATE OF id,origin,project,path,title,description ON findings
    BEGIN SELECT RAISE(ABORT, 'original findings are immutable'); END;
"""


def save_brief(db, run, plan):
    """Keep the original question once across checkpoints, rounds and executors."""
    brief = dict(request=plan["request"], scope=plan["scope"])
    db.execute(
        "INSERT INTO audit_briefs VALUES (?, ?) ON CONFLICT(run) DO NOTHING",
        (run, json.dumps(brief, ensure_ascii=False)),
    )


def audit_brief(root, run):
    with connect(root) as db:
        row = db.execute("SELECT brief FROM audit_briefs WHERE run=?", (run,)).fetchone()
        require(row is not None, f"missing original audit brief for {run}")
        return json.loads(row["brief"])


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
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        else:
            require(version == SCHEMA_VERSION, f"{path}: unsupported audit schema {version}")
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
    result = {k: row[k] for k in ("base", "run", "executor", "model", "effort")}
    if row["context"]:
        result["context"] = json.loads(row["context"])
    return result


def index_entry(item):
    title = textwrap.shorten(item["title"], width=100, placeholder="…")
    entry = dict(id=item["id"], path=item["path"], title=title)
    if item.get("assessment") == "rejected":
        entry["rejected"] = textwrap.shorten(item["assessment_reason"], width=160, placeholder="…")
    return entry


def under(path, roots):
    return any(p == "." or path == p or path.startswith(p + "/") for p in roots)


def filters(parser):
    parser.add_argument("--priority", choices=(*PRIORITIES, "all"))
    parser.add_argument(
        "--assessment",
        choices=(*ASSESSMENTS, "all"),
        help="default: accepted for open findings, all for closed findings",
    )
    parser.add_argument("--run", help="only discoveries originating in this audit")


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
):
    with connect(root) as db:
        if run:
            require(
                db is not None
                and db.execute(
                    "SELECT 1 FROM passes WHERE run=? AND kind IN ('audit','checkpoint')", (run,)
                ).fetchone(),
                "unknown audit or no saved passes",
            )
        assessment = assessment or ("all" if closed else "accepted")
        total = None
        if window and db is not None and not selectors:
            where, args = summary_filters(
                project, closed, run, (), assessment, priority
            )
            source = "FROM findings f"
            if assessment != "all" or priority not in (None, "all"):
                source += LATEST_ASSESSMENT
                args = [*ASSESSMENTS, *args]
            total = db.execute(f"SELECT count(*) {source} WHERE {where}", args).fetchone()[0]
        items = summaries(
            db, project, closed, run, selectors=selectors, assessment=assessment, priority=priority,
            window=window if total is not None else None,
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
        require(db is not None, "missing audit journal")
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


def summary_filters(project, closed, run, selectors, assessment, priority):
    """Keep ID and origin lookups indexable even when the caller also specifies a project."""
    where = ["f.closed_by IS NOT NULL" if closed else "f.closed_by IS NULL"]
    args = []
    if run is not None:
        where.append("f.origin IN (SELECT id FROM passes WHERE run=?)")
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
    db, project, closed, run=None, *, selectors=(), assessment="all", priority=None, window=None
):
    """Keep full titles and ownership for selection, without loading evidence."""
    result = []
    if db is None:
        return result
    where, args = summary_filters(project, closed, run, selectors, assessment, priority)
    limit = ""
    if window:
        offset, size = window
        limit = " LIMIT ? OFFSET ?"
        args.extend([size, offset])
    rows = db.execute(
        f"""SELECT f.id, f.path, f.title, f.project,
                   coalesce(a.action, 'pending') AS assessment, a.evidence AS assessment_reason,
                   a.priority
            FROM findings f {LATEST_ASSESSMENT}
            WHERE {where} ORDER BY f.id{limit}""",
        (*ASSESSMENTS, *args),
    )
    return [summary(row) for row in rows]


def summary(row):
    item = dict(id=code(row["id"]), project=row["project"], path=row["path"],
                title=row["title"], assessment=row["assessment"])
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
        """SELECT f.*, p.* FROM findings f JOIN passes p ON p.id=f.origin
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
        """SELECT finding, action, evidence, priority, passes.* FROM notes
           JOIN passes ON passes.id=notes.pass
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


def selection(items, *, repair=False):
    """Keep provenance in the journal and prior decisions out of independent assessment."""
    keys = ("id", "project", "path", "title", "description")
    if repair:
        keys += ("base", "assessment_reason", "priority")
    rows = []
    for item in items:
        row = {k: item[k] for k in keys if k in item}
        evidence = [
            n["evidence"] for n in item["notes"]
            if n["action"] in ("found", "update") and n["evidence"]
        ]
        if evidence:
            row["evidence"] = evidence
        rows.append(row)
    return rows


def note(db, number, receipt, action, evidence, priority=None):
    # A pass may already contain thousands of unrelated notes.
    db.execute(
        """INSERT INTO notes(finding,pass,action,evidence,priority)
           SELECT ?,?,?,?,? WHERE NOT EXISTS (
               SELECT 1 FROM notes INDEXED BY by_finding
               WHERE finding=? AND pass=? AND action=? AND evidence=?)""",
        (number, receipt, action, evidence, priority, number, receipt, action, evidence),
    )


def matching(db, project, path, title, description, receipt=None):
    """Ignore transport whitespace without changing stored Markdown or code indentation."""
    rows = db.execute(
        f"""SELECT f.id, f.closed_by, f.description, n.finding FROM findings f
           LEFT JOIN notes n INDEXED BY by_finding
           ON n.finding=f.id AND n.pass=? AND n.action='found'
           WHERE f.project=? AND f.path=? AND {TITLE_KEY}=?
           ORDER BY n.finding IS NOT NULL DESC""",
        (receipt, project, path, title.strip(" \t\r\n")),
    )

    def body(value):
        return value.replace("\r\n", "\n").rstrip(" \t\r\n")

    expected = body(description)
    return [row for row in rows if body(row["description"]) == expected]


def observe(db, project, receipt, item, known_ids):
    fields = (item["path"], item["title"], item["description"])
    # A checkpoint may have joined another executor's finding before it closed.
    matches = matching(db, project, *fields, receipt)
    # An issue known at dispatch may have been closed while this audit was running.
    if any(code(row["id"]) in known_ids for row in matches):
        return
    row = next((r for r in matches if r["finding"] or r["closed_by"] is None), None)
    if row:
        number = row["id"]
    else:
        number = db.execute(
            """INSERT INTO findings (origin,project,path,title,description)
               VALUES (?,?,?,?,?)""",
            (receipt, project, *fields),
        ).lastrowid
    note(db, number, receipt, "found", item.get("evidence", ""))


def record(root, plan, batch, name, report, data, *, finished=None, current=True, partial=False):
    """Merge checkpoints into one pass. A finalized pass is immutable on replay."""
    model = plan["models"][name]
    kind = plan["kind"]
    if partial:
        kind = "triage-partial" if kind == "triage" else "checkpoint"
    project = plan["repository"]
    with connect(root, write=True) as db:
        cursor = db.execute(
            """INSERT INTO passes
               (run,batch,executor,model,effort,base,kind,finished,report,context,project)
               VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run,batch,executor)
               DO UPDATE SET kind=excluded.kind, finished=excluded.finished, report=excluded.report
               WHERE passes.kind IN ('checkpoint','triage-partial') RETURNING id""",
            (
                plan["id"],
                batch,
                name,
                model["model"],
                model["effort"],
                plan["base"],
                kind,
                finished or time.time(),
                str(report),
                json.dumps(plan["context"]) if plan.get("context") else None,
                project,
            ),
        )
        row = cursor.fetchone()
        if plan["kind"] == "fix":
            if row is None:
                # The SQLite transaction committed before the delivery receipt was saved.
                done = db.execute(
                    """SELECT finding FROM notes JOIN passes ON notes.pass=passes.id
                       WHERE run=? AND batch=? AND executor=? AND action='close'""",
                    (plan["id"], batch, name),
                )
                closed = {code(n[0]) for n in done}
                return {k: "close" if k in closed else "skipped" for k in data}
            return close(db, plan, project, row[0], data, current)
        if row is None:
            return
        receipt = row[0]
        if plan["kind"] == "triage":
            for item in data:
                identity = item["id"]
                number = int(identity[2:])
                if db.execute(
                    """SELECT 1 FROM findings WHERE id=? AND project=?
                       AND closed_by IS NULL AND ?=(SELECT count(*) FROM notes WHERE finding=?)""",
                    (number, project, plan["versions"][identity], number),
                ).fetchone():
                    action, reason = item["assessment"], item["reason"]
                    priority = item.get("priority")
                    validate_decision(action, priority, reason)
                    note(db, number, receipt, action, reason, priority)
            return
        save_brief(db, plan["id"], plan)
        known_ids = set(plan.get("known_ids", ()))
        known_ids.update(item["id"] for item in plan.get("earlier_findings", ()))
        for item in data:
            observe(db, project, receipt, item, known_ids)


def close(db, plan, project, receipt, closures, current):
    status = {}
    for identity, why in closures.items():
        if not current:
            status[identity] = "base-changed"
            continue
        number = int(identity[2:])
        version = plan.get("versions", {}).get(identity)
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


def assessed(root, plan, reports):
    """Keep reasons out of normal status and distinguish a missing receipt from all skipped."""
    with connect(root) as db:
        row = db.execute(
            "SELECT id FROM passes WHERE kind='triage' AND run=? AND batch=?",
            (plan["id"], plan["group"]),
        ).fetchone()
        if not row:
            return None
        counts = dict.fromkeys(ASSESSMENTS, 0)
        priorities = dict.fromkeys(PRIORITIES, 0)
        for action, priority, count in db.execute(
            "SELECT action,priority,count(*) FROM notes WHERE pass=? GROUP BY 1,2", (row["id"],)
        ):
            counts[action] += count
            if action == "accepted":
                priorities[priority] += count
        result = dict(counts=counts, priorities=priorities)
        if reports:
            result["decisions"] = {
                code(n): dict(assessment=action, priority=priority, reason=why)
                for n, action, priority, why in db.execute(
                    "SELECT finding,action,priority,evidence FROM notes WHERE pass=?", (row["id"],)
                )
            }
        return result


def recorded_rounds(root, run):
    """Only final receipts count, even for reports without findings."""
    with connect(root) as db:
        if db is None:
            return {}
        return dict(
            db.execute(
                """SELECT executor, MAX(batch) FROM passes
                   WHERE run=? AND kind='audit' GROUP BY executor""",
                (run,),
            )
        )


def earlier_findings(root, run, name, number):
    """A continuation sees only its own earlier rounds, even in a mixed audit."""
    with connect(root) as db:
        rows = db.execute(
            """SELECT DISTINCT f.id, f.path, f.title FROM findings f
               JOIN notes n ON n.finding=f.id JOIN passes p ON p.id=n.pass
               WHERE p.run=? AND p.executor=? AND p.batch<? AND n.action='found'
               ORDER BY f.id""",
            (run, name, number),
        )
        return [
            index_entry(dict(id=code(row["id"]), path=row["path"], title=row["title"]))
            for row in rows
        ]


def results(root, run):
    with connect(root) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT DISTINCT n.finding, n.action, p.executor, p.batch
               FROM notes n JOIN passes p ON n.pass=p.id
               WHERE p.run=? ORDER BY p.batch, p.executor, n.finding""",
            (run,),
        )
        return [
            dict(id=code(num), action=act, executor=name, batch=batch)
            for num, act, name, batch in rows
        ]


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
                return dict(id=code(duplicate["id"]), status="open", already_open=True)
        db.execute("UPDATE findings SET closed_by=NULL, reason=NULL WHERE id=?", (number,))
    return dict(id=identity, status="open")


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
