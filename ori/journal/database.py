"""Own the schema and transactions of each project's durable journal."""

import sqlite3
from contextlib import closing, contextmanager

from ori.common.task_tree import require
from ori.storage import paths

VERSION = 6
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
    action TEXT, kind TEXT, planned INTEGER, finished INTEGER, files INTEGER, request_url TEXT
);
CREATE TABLE finding_stats (
    marker TEXT PRIMARY KEY, sample INTEGER, priority TEXT, blocker INTEGER,
    attribution TEXT, test INTEGER, prepared INTEGER DEFAULT (unixepoch()),
    verdict TEXT
) WITHOUT ROWID;
CREATE TABLE review_decisions (
    observation INTEGER NOT NULL REFERENCES observations,
    sample INTEGER NOT NULL REFERENCES review_samples,
    assessment INTEGER REFERENCES assessments, decision TEXT, marker TEXT UNIQUE,
    prior_assessment INTEGER NOT NULL,
    PRIMARY KEY (observation,sample)
);
CREATE INDEX by_sample ON review_decisions(sample);
CREATE TABLE finding_publications (
    scope TEXT, iid INTEGER, revision TEXT, identity TEXT, payload TEXT, marker TEXT,
    discussion TEXT, root_note, discarded INTEGER DEFAULT 0,
    PRIMARY KEY (scope, iid, revision, identity), UNIQUE(marker)
);
CREATE INDEX publication_thread ON finding_publications(scope, iid, discussion);
CREATE VIEW review_history AS
    SELECT d.observation, d.sample, s.scope, s.iid, s.version, s.base, s.head, d.assessment,
           d.decision, p.discussion, p.root_note, f.verdict, f.blocker,
           s.request_url
    FROM review_decisions d JOIN review_samples s ON s.id=d.sample
    LEFT JOIN finding_publications p ON p.scope=s.scope AND p.iid=s.iid
        AND (p.marker=d.marker OR p.discussion=json_extract(d.decision, '$.discussion'))
    LEFT JOIN finding_stats f ON f.marker=p.marker;

CREATE VIEW observation_state AS
    SELECT o.id, o.source, o.assignment, o.provenance, d.sample,
           coalesce((SELECT max(a.id) FROM assessments a WHERE a.observation=o.id
                     AND (d.sample IS NULL OR (a.assignment IS NULL
                          AND a.id>max(d.prior_assessment,coalesce(d.assessment,0))))),
                    d.assessment) AS assessment
    FROM observations o LEFT JOIN review_decisions d ON d.observation=o.id AND d.sample=(
        SELECT max(sample) FROM review_decisions WHERE observation=o.id);

CREATE TABLE followups (
    scope TEXT, iid INTEGER, revision TEXT, threads TEXT, note_id,
    PRIMARY KEY (scope, iid, revision)
);
CREATE TABLE review_receipts (
    scope TEXT, iid INTEGER, worker TEXT, version TEXT, summary TEXT NOT NULL, threads_at TEXT,
    PRIMARY KEY (scope, iid, worker, version)
);
CREATE TABLE mr_chats (
    scope TEXT NOT NULL, iid INTEGER NOT NULL, provider TEXT NOT NULL, thread_id TEXT NOT NULL,
    PRIMARY KEY(scope, iid)
);
"""


def path(project):
    return paths.project(project) / "journal.sqlite3"


def initialize(db, project):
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


def ensure(db, project, *, create=False):
    """Validate ownership. Serialize concurrent first use before installing any tables."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if create and not version:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
        if not version and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            initialize(db, project)
            return
    require(version == VERSION, f"{project}: unsupported journal schema {version}")
    require(db.execute("SELECT 1 FROM owner WHERE project=?", (project,)).fetchone(),
            f"journal does not belong to {project}")


@contextmanager
def session(project, *, write=False, create=False, timeout=30):
    """Open one project journal. The caller owns transaction boundaries between forge calls."""
    file = path(project)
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
    uri = file.as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA recursive_triggers = ON")
        if not write:
            db.execute("PRAGMA query_only = ON")
        if (not create and not db.execute("PRAGMA user_version").fetchone()[0]
                and not db.execute("SELECT 1 FROM sqlite_schema").fetchone()):
            require(not write, f"no journal for {project}")
            yield None
            return
        with db:
            ensure(db, project, create=create)
            if db.in_transaction:
                file.chmod(0o600)
        yield db


@contextmanager
def connect(project, *, write=False, create=False, timeout=30):
    """Keep one consistent snapshot for the operation."""
    with session(project, write=write, create=create, timeout=timeout) as db:
        if db is None:
            yield None
            return
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
