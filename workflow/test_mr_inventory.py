"""Exercise disposable observations separately from authoritative live actions."""

import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fixture_projects import fixture
from git_ops import git
from mr.inventory import MAX_AGE, Inventory, age, fetch
from mr.monitor import Monitor
from mr.review.session import Review
from mr.threads import completion_marker
from test_mr_github import MESSAGES, VIEWER, Fixture, page
from test_mr_monitor import FakeGitLab, note, version


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.home, "init", "-q")
        self.cache = Inventory(self.home, fixture("app"), self.home / "journal")
        self.api = FakeGitLab()
        self.item = self.api.add(1)
        self.client = self.enterContext(patch("mr.forge.bind.client", return_value=self.api))

    def test_views_are_local_until_explicit_refresh_even_when_stale(self):
        with patch("mr.inventory.time.time", return_value=100):
            initial = self.cache.load(everyone=True)
        self.api.add(2)
        self.assertEqual(self.cache.load(everyone=False), initial)
        self.client.assert_called_once()
        self.assertTrue(age(initial)["stale"])
        current = self.cache.load(everyone=True, refresh=True)
        self.assertEqual(len(current["requests"]), 2)
        self.assertFalse(age(current)["stale"])
        self.assertFalse((self.home / "journal").exists())

    def test_failed_refresh_retains_the_original_time_and_recovers(self):
        before = self.cache.load(everyone=True)
        with patch.object(self.api, "list_open", side_effect=OSError("offline")):
            after = self.cache.load(everyone=True, refresh=True)
            self.assertEqual(after, dict(before, error="offline"))
            self.assertTrue(age(after)["stale"])
            self.assertEqual(self.cache.read(), after)
            with self.assertRaisesRegex(OSError, "offline"):
                self.cache.load(everyone=True, worker=self.api)
        self.assertFalse(age(self.cache.load(everyone=True, worker=self.api))["stale"])

    def test_coverage_account_and_origin_are_checked(self):
        self.assertFalse(self.cache.load(everyone=False)["requests"])
        self.assertEqual(len(self.cache.load(everyone=True)["requests"]), 1)
        self.api.scope = "gitlab/host/10/42"
        self.api.user_id = 42
        with (patch.object(self.api, "list_open", side_effect=OSError("offline")),
              self.assertRaises(OSError)):
            self.cache.load(everyone=True, refresh=True)
        self.assertEqual(self.cache.load(everyone=True, worker=self.api)["user_id"], 42)
        git(self.home, "remote", "add", "origin", "host:other")
        other = Inventory(self.home, fixture("app"), self.home / "journal")
        self.assertIsNone(other.read())

    def test_concurrent_refreshes_share_one_remote_read(self):
        barrier = threading.Barrier(2)
        read = self.cache.read
        local = threading.local()

        def concurrent_read():
            data = read()
            if not getattr(local, "started", False):
                local.started = True
                barrier.wait(timeout=10)
            return data

        with (patch.object(self.cache, "read", side_effect=concurrent_read),
              ThreadPoolExecutor(2) as pool):
            jobs = [pool.submit(self.cache.load, everyone=True, refresh=True) for _ in range(2)]
            self.assertEqual(jobs[0].result(), jobs[1].result())
        self.client.assert_called_once()

    def test_claim_checks_the_live_revision_and_reuses_only_recent_lists(self):
        with closing(sqlite3.connect(":memory:")) as db:
            monitor = Monitor(Review(self.api, db, MESSAGES))
            monitor.scan(summary=True)
            self.cache.load(everyone=True)
            self.item["version"] = version(21, head="new")
            with patch.object(self.api, "list_open", side_effect=AssertionError):
                result = monitor.take_next(cache=self.cache, review_existing=True)
                self.assertEqual(result["version"]["head"], "new")
            self.api.add(2)
            now = self.cache.read()["updated_at"] + MAX_AGE
            with patch("mr.inventory.time.time", return_value=now):
                self.assertEqual(monitor.take_next(cache=self.cache)["iid"], 2)

    def test_only_compact_facts_and_exact_markers_survive(self):
        marker = completion_marker(self.item["version"])
        self.item.update(description="private", ci={"url": "private"}, discussions=[
            dict(id="a", status="open", notes=[note(1, 1, body="private")]),
            dict(id="b", status="comment", notes=[note(2, 1, body="private\n" + marker)]),
        ])
        result = self.cache.load(everyone=True)
        self.assertNotIn("private", json.dumps(self.cache.read()))
        finding, receipt = result["requests"][0]["discussions"]
        self.assertTrue(finding["fingerprint"])
        self.assertEqual(receipt["notes"][0]["body"], marker)

    def test_github_batches_prs_and_shares_target_ref(self):
        api = Fixture()
        row, = api.list_open()
        prs = [dict(row, iid=n) for n in (1, 2)]

        def response(document, variables):
            for n in (1, 2):
                self.assertIn(f"pr{n}: pullRequest(number:{n})", document)
            approval = dict(id="review", state="APPROVED", author=dict(id=VIEWER["node_id"]))
            pr = dict(headRefOid="head", headRefName="topic", baseRefName="master",
                      comments=page([]), reviews=page([approval]), reviewThreads=page([]))
            return dict(data=dict(repository=dict(pr1=dict(pr, number=1),
                                                  pr2=dict(pr, number=2, headRefOid="moved"))))

        with (patch.object(api, "list_open", return_value=prs),
              patch.object(api, "graphql", side_effect=response) as graphql,
              patch.object(api, "branch_tip", side_effect=AssertionError),
              patch.object(api, "compare", wraps=api.compare) as compare,
              patch.object(api, "read", side_effect=AssertionError)):
            first, moved = fetch(api, everyone=True)["requests"]
        self.assertTrue(first["approved"])
        self.assertIn("changed", moved["error"])
        graphql.assert_called_once()
        compare.assert_called_once_with("tip", "head")

    def test_truncated_github_feedback_loads_the_complete_history(self):
        api = Fixture()
        query = api.graphql

        def truncated(document, variables):
            response = query(document, variables)
            if "fragment Inventory" in document:
                response["data"]["repository"]["pr1"]["reviews"] = page([], "more")
            return response

        with (patch.object(api, "graphql", side_effect=truncated),
              patch.object(api, "discussions", return_value=[]) as complete):
            row, = fetch(api, everyone=True)["requests"]
        self.assertNotIn("error", row)
        complete.assert_called_once_with(1)
