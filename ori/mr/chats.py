"""One local development chat per forge account, repository and request."""

import sqlite3
from contextlib import closing

from ori.agents import chats as agent_chats
from ori.project import registry as project_registry


def database():
    return project_registry.state_file().with_name("mr-chats.sqlite3")


def publication_chat(scope):
    if ref := agent_chats.current():
        return dict(scope=scope, provider=ref.provider, thread_id=ref.thread_id)
    return None


def remember(chat, iid):
    """Retries and updates from other chats must preserve the original link."""
    path = database()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS links (
            scope TEXT NOT NULL, iid INTEGER NOT NULL,
            provider TEXT NOT NULL, thread_id TEXT NOT NULL,
            PRIMARY KEY(scope, iid)
        )""")
        db.execute("""INSERT INTO links (scope, iid, provider, thread_id)
                      VALUES (:scope, :iid, :provider, :thread_id)
                      ON CONFLICT(scope, iid) DO NOTHING""", dict(chat, iid=iid))


def links():
    """Status is read-only and remains available without the local link store."""
    try:
        path = database()
        if path.exists():
            uri = path.as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                rows = db.execute("SELECT scope, iid, provider, thread_id FROM links")
                return {(scope, iid): agent_chats.ChatRef(provider, tid)
                        for scope, iid, provider, tid in rows}
    except (OSError, sqlite3.Error):
        pass
    return {}
