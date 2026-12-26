"""Chat references belong to the calling integration, independently of job execution."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from ori.agents import chats
from ori.agents.chats import ChatRef


class ChatTest(unittest.TestCase):
    def test_codex_caller_and_stored_links_do_not_need_an_executor(self):
        tid = "01990000-0000-7000-8000-000000000001"
        with patch.dict(os.environ, CODEX_THREAD_ID=tid), patch("ori.agents.CLI_EXECUTORS", {}):
            ref = chats.current()
        self.assertEqual(ref, ChatRef("codex", tid))
        with patch.dict(os.environ):
            os.environ.pop("CODEX_THREAD_ID", None)
            self.assertIsNone(chats.current())
            self.assertEqual(ref.url, "codex://threads/" + tid)
        with patch.dict(os.environ, CODEX_THREAD_ID="new"):
            self.assertIsNone(chats.current())
        with patch("ori.agents.codex.state.reader", side_effect=AssertionError):
            for unknown in (ChatRef("unknown", tid), ChatRef("codex", "invalid")):
                self.assertIsNone(unknown.url)
                self.assertEqual(chats.names({unknown}), {})

    def test_names_are_scoped_to_the_saved_provider(self):
        first, second = Mock(), Mock()
        first.names.return_value = {"same": "First"}
        second.names.return_value = {"same": "Second"}
        a = ChatRef("one", "same")
        b = ChatRef("two", "same")
        with patch.dict(chats.PROVIDERS, {"one": first, "two": second}, clear=True):
            self.assertEqual(chats.names([a, a, b]), {a: "First", b: "Second"})
        first.names.assert_called_once_with({"same"})
        second.names.assert_called_once_with({"same"})

    def test_codex_reads_current_names_by_id_only(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, CODEX_SQLITE_HOME=str(home)))
        path = home / "state_5.sqlite"
        ref = ChatRef("codex", "01990000-0000-7000-8000-000000000001")
        self.assertEqual(chats.names({ref}), {})
        self.assertFalse(path.exists())
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, name, title, archived)")
            db.execute("INSERT INTO threads VALUES (?, NULL, 'Private prompt', 1)",
                       (ref.thread_id,))
            db.execute("INSERT INTO threads VALUES ('other', 'ORI review', 'Other', 0)")
        self.assertEqual(chats.names({ref}), {})
        for name in ("First name", "Renamed"):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE threads SET name=? WHERE id=?", (name, ref.thread_id))
            self.assertEqual(chats.names({ref}), {ref: name})
        (home / "state_10.sqlite").write_bytes(b"broken")
        self.assertEqual(chats.names({ref}), {})
        self.assertEqual(ref.url, "codex://threads/" + ref.thread_id)
