"""Keep review and publication evidence across journal reopens."""

import json
import time
import unittest
from unittest.mock import Mock

from ori.common.git import CheckError
from ori.journal import database
from ori.mr.model import digest
from ori.mr.monitor import Monitor
from ori.mr.review.findings import FindingJournal
from ori.mr.review.session import Review
from ori.mr.threads import completion_marker, fingerprint, reply_marker
from tests.cli.mr_database import journal
from tests.cli.test_mr_github import MESSAGES
from tests.cli.test_mr_snapshot import GitLabFixture


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.api = GitLabFixture()
        self.scope = self.api.scope
        self.db = self.enterContext(journal())
        self.current = self.api.review_snapshot(1)["version"]
        self.key = self.scope, 1, digest(self.current)
        with self.db:
            self.db.execute("INSERT INTO initialized VALUES (?)", (self.scope,))
            checkpoint = dict(version=self.current, reviewed_from=None, order=1,
                              passes=dict(scope="empty", paths=[], required=[], results={}))
            self.db.execute("INSERT INTO checkpoints VALUES (?, 1, 'reviewed', ?)",
                            (self.scope, json.dumps(checkpoint)))

    def reopen(self):
        monitor = Review(self.api, self.db, MESSAGES)
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], database.VERSION)
        return monitor

    def test_completed_review_recognizes_the_original_note_after_a_diff_refresh(self):
        with self.db:
            self.db.execute("INSERT INTO followups VALUES (?, ?, ?, '{}', 42)", self.key)
        summary = dict(id=42, author=dict(id=1), body="Done\n\n" + completion_marker(self.current))
        comment = dict(id="note", status="comment", notes=[summary])
        self.api.discussions = Mock(return_value=[comment])
        self.api.number = 2
        self.api.start = self.api.tip = "next"
        monitor = self.reopen()
        self.assertTrue(Monitor(monitor).initialized())
        self.assertEqual(monitor.state.checkpoint(1)["version"], self.current)
        self.assertEqual(monitor.show(1)["completion_note_id"], 42)
        self.assertEqual(monitor.start(1)["reason"], "reviewed")

    def test_ownership_verdict_and_reply_receipt_survive_restart(self):
        root = dict(id=3, author=dict(id=1), body="Review")
        snapshot = fingerprint(dict(version=self.current), "open", [root], None)
        verdict = dict(status="fixed", seen_at="seen")
        with self.db:
            self.db.execute("INSERT INTO agent_threads VALUES (?,1,'thread',3)", (self.scope,))
            self.db.execute("INSERT INTO thread_reviews VALUES (?,1,'thread',?,'seen',?,0)",
                            (self.scope, snapshot, json.dumps(verdict)))
        thread = dict(id="thread", status="open", notes=[root])
        self.api.discussions = Mock(return_value=[thread])
        monitor = self.reopen()
        first = monitor.show(1)
        self.assertEqual(first["discussions"][0]["verdict"], verdict)
        body = "Confirmed"
        reply = body + "\n\n" + reply_marker(self.current, "thread", body, "seen")
        thread["notes"].append(dict(id=4, author=dict(id=1), body=reply))
        item = monitor.show(1)
        self.assertEqual(item["discussions"][0]["verdict"]["status"], "fixed")
        self.api.reply = Mock(side_effect=AssertionError("duplicate reply"))
        receipt = monitor.threads.update(item, "thread", body, None, "seen")
        self.assertEqual(receipt, {"reply": 4})

    def test_active_plan_and_pending_publication_keep_their_evidence(self):
        plan = dict(version=self.current, order=1, action="full_review", worker="one",
                    started_at=1, passes=dict(required=["code"], paths=["file"], results={}))
        findings = FindingJournal(self.db, self.scope, 1)
        payload = dict(body="Pending")
        with self.db:
            self.db.execute("INSERT INTO claims VALUES (?,1,'token',?,?)",
                            (self.scope, time.time() + 3600, json.dumps(plan)))
            marker = findings.prepare(1, plan, payload)
        monitor = self.reopen()
        item = monitor.show(1, "token")
        self.assertEqual(item["review_plan"]["passes"], plan["passes"])
        self.assertEqual(item["pending_publications"][0]["version"], self.current)
        self.assertEqual(monitor.findings.prepare(1, plan, payload), marker)
        self.assertEqual(monitor.findings.retry(1, self.current, marker), payload)

    def test_position_identity_uses_patch_coordinates_and_delivery_keeps_exact_pins(self):
        journal = FindingJournal(self.db, self.scope, 1)
        first = dict(version=self.current)
        amended = dict(version=dict(self.current, head="new", base="next"),
                       reviewed_as=self.current)
        for i, position in enumerate((dict(path="file"), dict(path="file", side="RIGHT", line=4),
                                      dict(old_path="file", new_path="file", new_line=4,
                                           base=self.current["base"]))):
            original = dict(body="Fix", position=dict(position, head=self.current["head"]))
            moved = dict(original, position=dict(position, head="new"))
            if "base" in position:
                moved["position"]["base"] = "next"
            marker = journal.prepare(1, first, original)
            root = dict(id=i + 1, author=dict(id=1), body="Fix\n\n" + marker,
                        position=original["position"])
            journal.confirm(1, marker, dict(id=str(i), status="open", notes=[root]))
            self.assertTrue(journal.already_published(1, self.current, moved))
            self.assertEqual(journal.prepare(1, amended, moved), marker)
            self.assertEqual(journal.retry(1, self.current, marker), original)
            with self.assertRaisesRegex(ValueError, "revision"):
                journal.retry(1, amended["version"], marker)
        other = dict(body="Fix", position=dict(path="file", side="RIGHT", line=5, head="new"))
        self.assertFalse(journal.already_published(1, self.current, other))

    def test_unsupported_schemas_leave_every_record_untouched(self):
        with self.db:
            issued = {"code": {"role": "code", "prompt": "file", "dispatch": {}}}
            self.db.execute("INSERT INTO claims VALUES (?,1,'token',?,?)",
                            (self.scope, time.time() + 3600, json.dumps(dict(issued=issued))))
        for version in (database.VERSION - 1, database.VERSION + 1):
            with self.subTest(version=version):
                self.db.execute(f"PRAGMA user_version={version}")
                original = list(self.db.iterdump())
                with self.assertRaisesRegex(CheckError, "unsupported journal schema"):
                    database.ensure(self.db, "app", create=True)
                self.assertEqual(list(self.db.iterdump()), original)
                self.assertEqual(self.db.execute("PRAGMA user_version").fetchone(), (version,))
