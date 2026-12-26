"""Read selected thread metadata from the current local Codex database."""

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from ori.common.git import CheckError


def reader():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    state = Path(os.environ.get("CODEX_SQLITE_HOME") or home)
    # Never search old databases for a thread missing from the current one.
    databases = {int(m[1]): path for path in state.glob("state_*.sqlite")
                 if (m := re.fullmatch(r"state_(\d+)\.sqlite", path.name))}
    uri = databases[max(databases)].resolve().as_uri() + "?mode=ro"
    return closing(sqlite3.connect(uri, uri=True, timeout=1))


def caller(thread_id):
    error = "cannot read the current Codex model, set ORI_CALLER_MODEL or pass --model"
    try:
        with reader() as db:
            row = db.execute("SELECT model,reasoning_effort FROM threads WHERE id=?",
                             (thread_id,)).fetchone()
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise CheckError(error) from exc
    if not row or not isinstance(row[0], str) or not row[0].strip():
        raise CheckError(error)
    model, effort = row
    if effort is not None and (not isinstance(effort, str) or not effort.strip()):
        raise CheckError(error)
    return model, effort
