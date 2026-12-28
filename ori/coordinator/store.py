"""Shared worker assignments and author receipts."""

import json
import sqlite3
from contextlib import closing, contextmanager

from ori.mr import state as journal

from . import plan


@contextmanager
def ledger():
    path = journal.state_file().with_name("coordinator.sqlite3")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, spec TEXT NOT NULL, fingerprint TEXT NOT NULL,
            cwd TEXT NOT NULL, created INTEGER NOT NULL, phase TEXT NOT NULL,
            thread TEXT UNIQUE, outcome TEXT, ended INTEGER, archived INTEGER DEFAULT 0
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS history ON jobs(fingerprint)")
        db.execute("""CREATE TABLE IF NOT EXISTS author_work (
            job INTEGER, iid INTEGER, pin TEXT NOT NULL, result TEXT, sha TEXT, reason TEXT,
            PRIMARY KEY(job, iid)
        )""")
        yield db


def task(row):
    return plan.Task(**json.loads(row["spec"]))
