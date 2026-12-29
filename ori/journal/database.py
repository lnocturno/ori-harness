"""Own the schema and transactions of each project's durable journal."""

import sqlite3
from contextlib import closing, contextmanager

from ori.common.task_tree import require
from ori.storage import paths

VERSION = 2
SCHEMA = """
CREATE TABLE owner (project TEXT PRIMARY KEY);
CREATE TABLE runs (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, request TEXT NOT NULL, started REAL NOT NULL,
    deadline REAL
);
CREATE TABLE assignments (
    id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs, slot TEXT NOT NULL,
    batch INTEGER NOT NULL, role TEXT NOT NULL, base TEXT NOT NULL,
    context TEXT NOT NULL, scope TEXT NOT NULL,
    executor TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL, timeout INTEGER,
    status TEXT NOT NULL, report TEXT, imported INTEGER NOT NULL DEFAULT 0,
    UNIQUE(run, batch, slot)
);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY, assignment TEXT NOT NULL REFERENCES assignments,
    number INTEGER NOT NULL, status TEXT NOT NULL, started REAL NOT NULL,
    elapsed_seconds REAL, execution_seconds REAL, usage TEXT, response TEXT, error TEXT,
    UNIQUE(assignment, number)
);
CREATE TABLE observations (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, base TEXT NOT NULL, created REAL NOT NULL,
    path TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
    cause TEXT, trigger TEXT, effect TEXT, evidence TEXT,
    provenance TEXT NOT NULL, assignment TEXT REFERENCES assignments, checkpoint TEXT,
    UNIQUE(assignment, checkpoint)
);
CREATE INDEX by_location ON observations(path, trim(title, char(9,10,13,32)));
CREATE TABLE findings (
    id INTEGER PRIMARY KEY, origin INTEGER UNIQUE NOT NULL REFERENCES observations,
    priority TEXT NOT NULL CHECK(priority IN ('high','normal','low')),
    status TEXT NOT NULL CHECK(status IN ('open','closed'))
);
CREATE TABLE links (
    observation INTEGER PRIMARY KEY REFERENCES observations,
    finding INTEGER NOT NULL REFERENCES findings
);
CREATE INDEX by_finding ON links(finding);
CREATE TABLE discussions (
    mr TEXT NOT NULL, thread TEXT NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
    observation INTEGER UNIQUE NOT NULL REFERENCES links,
    PRIMARY KEY(mr, thread, head, base)
);
CREATE TABLE assessments (
    id INTEGER PRIMARY KEY, observation INTEGER NOT NULL REFERENCES observations,
    verdict TEXT NOT NULL CHECK(verdict IN ('confirmed','rejected','duplicate','pending')),
    reason TEXT NOT NULL, evidence TEXT, attribution TEXT, assessor TEXT NOT NULL,
    created REAL NOT NULL, assignment TEXT REFERENCES assignments,
    priority TEXT CHECK(priority IN ('high','normal','low')),
    duplicate_of INTEGER REFERENCES observations,
    CHECK(priority IS NULL OR verdict='confirmed'),
    CHECK((verdict='duplicate') = (duplicate_of IS NOT NULL)),
    CHECK(duplicate_of != observation),
    UNIQUE(assignment, observation)
);
CREATE INDEX by_observation ON assessments(observation, id);
CREATE TABLE finding_history (
    id INTEGER PRIMARY KEY, finding INTEGER NOT NULL REFERENCES findings,
    action TEXT NOT NULL CHECK(action IN ('create','link','assess','close','reopen')),
    assessment INTEGER UNIQUE REFERENCES assessments, reason TEXT NOT NULL,
    actor TEXT NOT NULL, created REAL NOT NULL, assignment TEXT REFERENCES assignments
);
CREATE INDEX by_issue ON finding_history(finding, id);
"""


def path(project):
    return paths.project(project) / "journal.sqlite3"


def initialize(db, file, project):
    # executescript would release the writer lock during concurrent first use.
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    for table in ("observations", "assessments", "finding_history"):
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER prevent_{operation}_{table}
                           BEFORE {operation} ON {table}
                           BEGIN SELECT RAISE(ABORT, '{table} are immutable'); END""")
    db.execute("INSERT INTO owner VALUES (?)", (project,))
    db.execute(f"PRAGMA user_version = {VERSION}")
    file.chmod(0o600)


@contextmanager
def connect(project, *, write=False, create=False, snapshot=None):
    file = snapshot if snapshot is not None else path(project)
    for part in (file, file.parent, file.parents[1], file.parents[2]):
        require(not part.is_symlink(), f"refusing linked journal path {part}")
    if create:
        require(write, "creation requires a writer")
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not file.exists():
        require(not write, f"no journal for {project}")
        yield None
        return
    mode = "rwc" if create else "rw" if write else "ro"
    with closing(sqlite3.connect(file.as_uri() + "?mode=" + mode, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA recursive_triggers = ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if not version and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            if not create:
                require(not write, f"no journal for {project}")
                yield None
                return
            initialize(db, file, project)
        else:
            require(version == VERSION, f"{file}: unsupported journal schema {version}")
            require(db.execute("SELECT 1 FROM owner WHERE project=?", (project,)).fetchone(),
                    f"journal does not belong to {project}")
        yield db
