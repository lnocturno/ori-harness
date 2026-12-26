"""Identify and open local Codex conversations."""

import json
import os
import re
import sqlite3

from ori.agents.codex import state


def url(thread_id):
    if isinstance(thread_id, str) and re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread_id
    ):
        return f"codex://threads/{thread_id}"
    return None


def current_thread():
    thread_id = os.environ.get("CODEX_THREAD_ID")
    return thread_id if url(thread_id) else None


def names(thread_ids):
    """Only the display name is suitable for a label. The title can be a prompt."""
    try:
        with state.reader() as db:
            rows = db.execute("SELECT id, name FROM threads "
                              "WHERE id IN (SELECT value FROM json_each(?))",
                              (json.dumps(list(thread_ids)),))
            return {tid: name for tid, name in rows if isinstance(name, str) and name.strip()}
    except (OSError, ValueError, sqlite3.Error):
        return {}
