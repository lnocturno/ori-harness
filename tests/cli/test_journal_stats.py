"""Measure local work without relying on an installed project or a forge."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.investigation import records, runner
from ori.journal import database, query, repair, stats, store
from ori.mr.review import publication
from tests.cli.mr_database import assess, submit
from tests.cli.test_mr_monitor import FakeGitLab, ori_monitor, version
from tests.cli.test_mr_partial import DRAFT, OBSERVATION

ORI = Path(__file__).resolve().parents[2] / "bin/ori"


class JournalReports(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home / "config")))

    def cli(self, *args, human=False):
        result = subprocess.run([ORI, "journal", *args, *([] if human else ["--json"])],
                                capture_output=True, text=True, cwd=self.home)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout if human else json.loads(result.stdout)

    def test_status_counts_open_priorities_and_pending_evidence_across_projects(self):
        self.assertEqual(self.cli("status")["projects"], {})
        self.assertEqual(self.cli("stats")["total"]["attempts"], 0)
        self.assertFalse((self.home / "ori").exists())
        for project in ("app", "lib"):
            item = dict(path="file", title="Shared title", description="Evidence")
            store.add(project, "base", item, "high", "Verified")
        with database.connect("lib", write=True) as db:
            store.transition(db, "F-1", "close", "Fixed")
            store.observe(db, "audit", "head", item, {})
        report = self.cli("status")
        self.assertEqual(report["total"], dict(high=1, normal=0, low=0, closed=1, pending=1))
        self.assertEqual(report["projects"]["lib"]["high"], 0)
        self.assertIn("Pending", self.cli("status", human=True))
        self.assertEqual(self.cli("stats")["total"]["confirmed"], 2)
        self.assertEqual(self.cli("stats", "--source", "manual")["total"]["observations"], 2)
        self.assertEqual(self.cli("stats", "--project", "app")["total"]["confirmed"], 1)

    def test_filter_preserves_confirmation_from_a_different_source(self):
        item = dict(path="file", title="Original", description="Cause")
        store.add("app", "base", item, "high", "Verified")
        with database.connect("app", write=True) as db:
            store.observe(db, "audit", "head", item, {})
            store.assess(db, "O-2", "duplicate", "Same cause", duplicate_of="O-1")
        result = self.cli("stats", "--source", "audit")
        self.assertEqual(list(result["sources"]), ["audit"])
        self.assertEqual(result["total"]["observations"], 1)
        self.assertEqual(result["sources"]["audit"]["confirmed"], 1)

    def test_manual_assessment_supersedes_a_plan_without_rewriting_history(self):
        review, token = self.review()
        assess(review, token, {"O-1": dict(verdict="rejected")})
        with database.connect("app", write=True) as db:
            store.assess(db, "O-1", "confirmed", "Verified on main", priority="high")
        item, = query.select([], project="app", origin="review", assessment="confirmed")
        self.assertEqual(item["reviews"][0]["assessment"]["verdict"], "rejected")
        self.assertEqual(self.cli("stats")["models"]["model-a"]["confirmed"], 1)

    def test_receipt_recovered_after_a_push_keeps_the_original_publication_credit(self):
        review, token = self.review()
        assess(review, token)
        snap = review.show(1, token)
        publication.confirm(review, 1, token, snap["discussion_at"], "O-1", "In scope", DRAFT)
        post = self.api.create_thread

        def lost(*args):
            post(*args)
            raise TimeoutError

        with patch.object(self.api, "create_thread", side_effect=lost):
            with self.assertRaises(TimeoutError):
                publication.publish_ready(review, 1, token)
        hidden = self.item["discussions"].pop()
        review.release(1, token)
        self.item["version"] = version(21, head="next")
        token = review.start(1)["token"]
        review.review_passes(1, token, scope="standard")
        self.item["discussions"].append(hidden)
        review.show(1, token)
        assess(review, token, {"O-1": dict(discussion=hidden["id"])})
        report = stats.run("app", "review", 1)
        self.assertEqual(report["reviews"]["published"], 1)
        self.assertEqual(report["total"]["published"], 1)
        self.assertEqual(report["models"]["model-a"]["published"], 1)

    def test_request_filter_does_not_transfer_another_publication(self):
        review, token = self.review()
        assess(review, token)
        snap = review.show(1, token)
        draft = dict(DRAFT, finding=dict(DRAFT["finding"], blocker=True))
        publication.confirm(review, 1, token, snap["discussion_at"], "O-1", "In scope", draft)
        receipt = publication.publish_ready(review, 1, token)
        thread, = review.show(1, token)["discussions"]
        review.update_thread(1, token, receipt["discussion"], seen_at=thread["seen_at"],
                             verdict=dict(status="withdrawn", evidence="Guarded", remaining=None))
        self.api.add(2)
        second = review.start(2)["token"]
        review.review_passes(2, second, scope="standard")
        submit(review, 2, second, role="code", agent="worker2", models=["model-b"],
               findings=[OBSERVATION], coverage={"reviewed": ["a"]})
        assess(review, second, iid=2)
        review.decide(2, second, {"O-2": dict(status="private", reason="Out of scope")})
        with database.connect("app", write=True) as db:
            store.assess(db, "O-1", "confirmed", "Tracked", priority="high")
            store.assess(db, "O-2", "confirmed", "Same cause", priority="high", finding="F-1")
        self.assertEqual(self.cli("stats")["total"]["confirmed"], 1)
        first = self.cli("stats", "--project", "app", "--mr", "1")
        self.assertEqual(first["total"]["blockers"], 1)
        report = self.cli("stats", "--project", "app", "--mr", "2")
        self.assertEqual(report["reviews"]["published"], 0)
        for group in (report["total"], report["models"]["model-b"]):
            self.assertEqual(group["confirmed"], 1)
            for key in ("published", "withdrawn", "blockers"):
                self.assertEqual(group[key], 0)

    def test_deferral_links_only_the_same_request_thread_across_heads(self):
        review, token = self.review()
        assess(review, token)
        snap = review.show(1, token)
        publication.confirm(review, 1, token, snap["discussion_at"], "O-1", "In scope", DRAFT)
        receipt = publication.publish_ready(review, 1, token)
        mr = dict(mr=snap["web_url"].rstrip("/"), head=snap["version"]["head"],
                  thread=receipt["discussion"])
        cases = (dict(mr, head="later"), dict(mr, mr="other"), dict(mr, thread="other"))
        for expected, evidence in enumerate(cases, 1):
            item = dict(path="file", title=f"Claim {expected}", description="Cause")
            store.add("app", "base", item, "high", "Verified", mr=evidence)
            total = self.cli("stats")["total"]
            self.assertEqual((total["observations"], total["confirmed"]), (expected + 1, expected))

    def test_retry_costs_are_separate_from_discovery_and_assignment_counts(self):
        run = runner.Run("app", "sample", "audit", "Private request", 0)
        task = runner.Assignment(run, "A-1", 1, "auditor", "base", {}, ["file"],
                                 "native", "requested", "high", None)
        item = dict(path="file", title="One cause", description="Private details")
        with database.connect("app", write=True, create=True) as db:
            task.start(db, "first", 1)
            runner.finish(db, "first", 5, usage=dict(tokens={"input": 7}, execution_seconds=2))
            task.start(db, "second", 6)
            runner.finish(db, "second", 9, report={"done": True},
                          usage=dict(tokens={"input": 4}, model="observed"))
            for key in ("first", "second"):
                store.observe(db, "audit", "base", item, dict(attempt=key), assignment=task.id,
                              checkpoint=key)
            store.assess(db, "O-1", "confirmed", "Same defect", priority="normal")
            store.assess(db, "O-2", "confirmed", "Same defect", priority="normal")
        report = self.cli("stats", "--source", "audit")
        self.assertNotIn("Private", json.dumps(report))
        self.assertEqual(set(report["models"]), {"unknown", "observed"})
        total = report["total"]
        self.assertEqual((total["attempts"], total["interrupted_attempts"]), (2, 1))
        self.assertEqual((total["assignments"], total["completed"], total["interrupted"]),
                         (1, 1, 0))
        self.assertEqual((total["elapsed_seconds"], total["execution_seconds"]), (7, 2))
        self.assertEqual((total["measured"], total["metered"], total["tokens"]),
                         (1, 2, {"input": 11}))
        self.assertEqual((total["observations"], total["confirmed"]), (2, 1))
        self.assertEqual(report["roles"]["auditor"]["solo"], 1)
        self.assertEqual(report["models"]["observed"]["solo"], 0)
        self.assertEqual(self.cli("stats", "--source", "review")["total"]["attempts"], 0)
        self.assertIn("observed", self.cli("stats", human=True))

    def review(self):
        self.api = FakeGitLab()
        self.item = self.api.add(1)
        db = self.enterContext(database.session("app", write=True, create=True))
        self.enterContext(patch("ori.mr.review.passes.changed_files", return_value=[("a", "a")]))
        review = ori_monitor(self.api, db)
        token = review.start(1)["token"]
        review.review_passes(1, token, scope="standard")
        submit(review, 1, token, role="code", agent="worker", models=["model-a"],
               findings=[OBSERVATION], coverage={"reviewed": ["a"]})
        return review, token

    def test_history_and_contributions_follow_receipts_and_withdrawals_offline(self):
        review, token = self.review()
        submit(review, 1, token, role="tests", agent="second", models=["model-b"],
               findings=[OBSERVATION], coverage={"reviewed": []})
        assess(review, token, {"O-2": dict(verdict="duplicate", duplicate_of="O-1")})
        snap = review.show(1, token)
        publication.confirm(review, 1, token, snap["discussion_at"], "O-1", "In scope", DRAFT)
        pending = stats.run("app", "review", 1)["total"]
        self.assertEqual((pending["confirmed"], pending["published"]), (1, 0))
        receipt = publication.publish_ready(review, 1, token)
        thread, = review.show(1, token)["discussions"]
        review.update_thread(1, token, receipt["discussion"], seen_at=thread["seen_at"],
                             verdict=dict(status="withdrawn", evidence="Guarded", remaining=None))
        with (patch("ori.mr.forge.bind.open_forge", side_effect=AssertionError),
              patch("ori.mr.inventory.collect", side_effect=AssertionError),
              patch("ori.agents.codex.runs.observed", side_effect=AssertionError)):
            report = stats.run("app", "review", 1)
            self.assertEqual(stats.run("app", "review", 2)["total"]["attempts"], 0)
        total = report["total"]
        self.assertEqual((total["observations"], total["duplicate"]), (2, 1))
        self.assertEqual((total["confirmed"], total["published"], total["withdrawn"]), (1, 1, 1))
        for model in ("model-a", "model-b"):
            self.assertEqual(report["models"][model]["solo"], 0)
            self.assertEqual(report["models"][model]["withdrawn"], 1)
        self.assertEqual(report["roles"]["assessor"]["observations"], 0)
        page = self.cli("show", "--project", "app", "--mr", "1", "--limit", "1")
        self.assertEqual((page["total"], page["next_page"]), (2, 2))
        item, = page["items"]
        self.assertEqual(item["actual_model"], "model-a")
        self.assertNotIn("report", item)
        decision = item["reviews"][0]["decision"]
        self.assertEqual((decision["status"], decision["latest_verdict"]),
                         ("published", "withdrawn"))
        self.assertEqual(self.cli("show", "--project", "app", "--mr", "2")["total"], 0)
        self.assertIn("withdrawn", self.cli("show", "--project", "app", "--mr", "1", human=True))

    def test_new_review_changes_repair_evidence_without_a_finding_event(self):
        review, token = self.review()
        with database.connect("app", write=True) as db:
            store.assess(db, "O-1", "confirmed", "Verified on main", priority="high")
            store.observe(db, "manual", "base", dict(path="b.c", title="More", description="Trace"),
                          store.MANUAL)
            store.assess(db, "O-2", "confirmed", "Second trace", priority="high", finding="F-1")
        before, = query.select([], project="app", repair=True)
        pinned = repair.finding(before)["version"]
        review.release(1, token)
        self.item["version"] = version(21, head="new")
        token = review.start(1)["token"]
        review.review_passes(1, token, scope="standard")
        after, = query.select([], project="app", repair=True)
        self.assertEqual(before["version"], after["version"])
        self.assertEqual(repair.finding(after)["path"], "b.c")
        with database.connect("app", write=True) as db:
            result = records.close(db, {"versions": {"F-1": pinned}}, None, store.MANUAL,
                                   {"F-1": "verified"}, True)
        self.assertEqual(result, {"F-1": "finding-changed"})
        current = repair.finding(after)["version"]
        with database.connect("app", write=True) as db:
            result = records.close(db, {"versions": {"F-1": current}}, None, store.MANUAL,
                                   {"F-1": "checked both links"}, True)
        self.assertEqual(result, {"F-1": "close"})

    def test_pending_carried_evidence_cannot_enter_repairs(self):
        review, token = self.review()
        with database.connect("app", write=True) as db:
            store.assess(db, "O-1", "confirmed", "Verified on main", priority="high")
        path = OBSERVATION["location"].partition(":")[0]
        self.assertEqual(len(query.select([path], project="app", repair=True)), 1)
        review.release(1, token)
        self.item["version"] = version(21, head="new")
        token = review.start(1)["token"]
        review.review_passes(1, token, scope="standard")
        self.assertEqual(query.select([path], project="app", repair=True), [])
        finding, = query.select([], project="app", repair=True)
        self.assertIsNone(repair.finding(finding))
        self.assertEqual(finding["observations"][0]["assessments"][-1]["verdict"], "confirmed")
        assess(review, token)
        finding, = query.select([path], project="app", repair=True)
        self.assertEqual(repair.finding(finding)["path"], path)

    def test_carried_observation_uses_original_reviewer_and_current_decision(self):
        review, token = self.review()
        assess(review, token)
        with database.connect("app", write=True) as db:
            store.assess(db, "O-1", "pending", "Needs more evidence")
        review.release(1, token)
        self.item["version"] = version(21, head="next")
        token = review.start(1)["token"]
        review.review_passes(1, token, scope="standard")
        self.assertEqual(stats.status("app")["total"]["pending"], 1)
        item, = query.select([], project="app", origin="review", assessment="pending")
        self.assertEqual([r["head"] for r in item["reviews"]], ["b", "next"])
        self.assertEqual(item["reviews"][0]["assessment"]["verdict"], "confirmed")
        self.assertNotIn("assessment", item["reviews"][1])
        assess(review, token, {"O-1": dict(attribution="preexisting")})
        review.decide(1, token, {"O-1": dict(status="private", reason="Out of scope")})
        report = self.cli("stats", "--project", "app", "--source", "review", "--mr", "1")
        counts = report["models"]["model-a"]
        self.assertEqual((counts["observations"], counts["confirmed"], counts["published"]),
                         (1, 1, 0))
        self.assertEqual(report["reviews"]["plans"], 2)
        item, = self.cli("show", "--project", "app", "O-1")["items"]
        self.assertEqual(len(item["assessments"]), 3)
        self.assertEqual(item["reviews"][-1]["decision"]["status"], "private")
