"""Open a disposable project journal for MR unit tests."""

import sqlite3
from contextlib import closing, contextmanager

from ori.journal import database


@contextmanager
def journal(file=":memory:", *, timeout=5):
    with closing(sqlite3.connect(file, timeout=timeout)) as db:
        with db:
            database.ensure(db, "app", create=True)
        yield db
