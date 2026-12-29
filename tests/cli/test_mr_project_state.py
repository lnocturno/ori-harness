"""Exercise the MR workflow through file-backed project journals."""

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from ori.journal import database, store
from ori.mr import chats, state, threads
from ori.mr.review import stats, tasks
from ori.mr.review.findings import FindingJournal
from ori.mr.review.session import Review
from tests.cli.test_mr_github import MESSAGES
from tests.cli.test_mr_monitor import FakeGitLab


class ProjectReviews(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.api = FakeGitLab()
        self.version = self.api.add(1)["version"]
        self.scope = self.api.scope

    def test_first_writers_compete_for_one_claim_and_expiry_replaces_only_that_token(self):
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=10)
            with state.writer("app") as db:
                return Review(self.api, db, MESSAGES).claim(1, 20)

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: claim(), range(2)))
        winner, loser = sorted(outcomes, key=lambda row: not row["claimed"])
        self.assertEqual(loser, dict(claimed=False, reason="in_progress"))
        with state.writer("app") as db:
            review = Review(self.api, db, MESSAGES)
            with db:
                db.execute("UPDATE claims SET expires=0")
            next_token = review.claim(1, 20)["token"]
            self.assertNotEqual(next_token, winner["token"])
            self.assertFalse(review.release(1, winner["token"])["released"])
            self.assertTrue(review.release(1, next_token)["released"])

    def test_same_forge_identity_shares_locks_and_keeps_workspaces_and_stats_separate(self):
        item = dict(title="Manual", description="Details", path="test.py")
        store.add("app", "base", item, "normal", "Confirmed")
        with state.writer("app") as first, state.writer("lib") as second:
            app = Review(self.api, first, MESSAGES)
            lib = Review(self.api, second, MESSAGES)
            self.assertEqual(app.state.lock_dir, lib.state.lock_dir)
            self.assertNotEqual(tasks.directory(app, 1, "token"), tasks.directory(lib, 1, "token"))
            with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
                for review in (app, lib):
                    token = review.claim(1, 20)["token"]
                    review.review_passes(1, token, scope="standard")
            self.assertFalse(app.release(1, token)["released"])
            self.assertTrue(lib.release(1, token)["released"])
        with database.connect("app") as db:
            self.assertEqual(db.execute("SELECT title FROM observations").fetchone()[0], "Manual")
            self.assertEqual(db.execute("SELECT count(*) FROM claims").fetchone()[0], 1)
        result = stats.run(SimpleNamespace(project=None, iid=None))
        self.assertEqual(result["reviews"]["plans"], 2)

    def test_lost_publication_response_can_only_be_recovered_by_the_original_account(self):
        other = "gitlab/host/10/42"
        with state.writer("app") as db, db:
            marker = FindingJournal(db, self.scope, 1).prepare(1, self.version, dict(body="Fix"))
        thread = dict(id="thread", status="open", notes=[
            dict(id=45, author=dict(id=1), body="Fix\n\n" + marker),
        ])
        chats.remember("app", self.scope, dict(provider="editor", thread_id="one"), 1)
        with state.writer("app") as db, db:
            self.assertFalse(chats.links(db, other))
            self.assertEqual(FindingJournal(db, other, 42).reconcile(1, [thread]), [])
            self.assertFalse(threads.registered(db, other, 1))
            original = FindingJournal(db, self.scope, 1)
            self.assertEqual(original.reconcile(1, [thread]), [])
        with state.reader("app") as db:
            self.assertEqual(threads.registered(db, self.scope, 1), {"thread": 45})
            self.assertEqual(chats.links(db, self.scope)[1].thread_id, "one")
            self.assertTrue(FindingJournal(db, self.scope, 1).receipt(1, marker))
            self.assertIsNone(FindingJournal(db, other, 42).receipt(1, marker))
        with state.reader("lib") as db:
            self.assertFalse(threads.registered(db, self.scope, 1))
            self.assertFalse(chats.links(db, self.scope))
        self.assertFalse(database.path("lib").parent.exists())
