"""Read selected thread metadata from the current local Codex database."""

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def reader():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    state = Path(os.environ.get("CODEX_SQLITE_HOME") or home)
    # Never search old databases for a thread missing from the current one.
    databases = {int(m[1]): path for path in state.glob("state_*.sqlite")
                 if (m := re.fullmatch(r"state_(\d+)\.sqlite", path.name))}
    uri = databases[max(databases)].resolve().as_uri() + "?mode=ro"
    return closing(sqlite3.connect(uri, uri=True, timeout=1))
