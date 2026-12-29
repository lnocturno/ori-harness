"""One local development chat per project, forge account, repository and request."""

from ori.agents import chats as agent_chats
from ori.journal import database


def remember(project, scope, chat, iid):
    """Retries and updates from other chats must preserve the original link."""
    with database.connect(project, write=True, create=True) as db:
        db.execute("""INSERT INTO mr_chats (scope, iid, provider, thread_id)
                      VALUES (?, ?, ?, ?) ON CONFLICT(scope, iid) DO NOTHING""",
                   (scope, iid, chat["provider"], chat["thread_id"]))


def links(db, scope):
    rows = db.execute("SELECT iid, provider, thread_id FROM mr_chats WHERE scope=?", (scope,))
    return {iid: agent_chats.ChatRef(provider, tid) for iid, provider, tid in rows}
