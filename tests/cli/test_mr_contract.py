"""Exercise the shared review workflow without a platform client."""

import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ori.mr.review.plan as mr_plan
from ori.common.git import CheckError
from ori.journal import database
from ori.mr.model import ReviewForge, ReviewMessages, Revision
from ori.mr.review.session import Review
from ori.mr.threads import completion_marker
from tests.cli.mr_database import journal, submit, transport


class ReviewContractTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=home, XDG_STATE_HOME=home))
        self.db = self.enterContext(journal())
        self.forge = Mock(spec=ReviewForge, scope="service/host/repo/account",
                         user_id="account", project="repo", repo=Path("."))
        self.forge.placement.return_value = (None, None)
        self.forge.reference.side_effect = lambda iid: f"request {iid}"
        self.messages = Mock(spec=ReviewMessages)
        self.messages.format_finding.return_value = "Project finding"
        self.messages.format_reply.return_value = "Project reply"
        self.messages.review_note.return_value = "Project summary"
        self.version = Revision(
            id="revision-z", base="base", head="head",
            source_repository="host/fork", source_branch="topic",
            target_repository="host/repo", target_branch="main",
        )
        self.item = dict(iid=1, draft=False, state="open", version=self.version,
                         web_url="https://host/repo/requests/1",
                         author=dict(id="author"), discussions=[], ci=None, diff=self.version)
        self.forge.review_snapshot.side_effect = self.snapshot
        self.forge.discussion_snapshot.side_effect = self.snapshot
        self.forge.pin_revision.side_effect = lambda iid: self.snapshot(iid, discussions=False)
        self.monitor = Review(self.forge, self.db, self.messages)

    def snapshot(self, iid, *, discussions=True, ci=True):
        self.assertEqual(iid, 1)
        item = copy.deepcopy(self.item)
        if not discussions:
            del item["discussions"]
        return item

    def note(self, body):
        return dict(id="007", author=dict(id=self.forge.user_id), body=body)

    def test_opaque_versions_and_message_ids_survive_completion_and_restart(self):
        def post(iid, body):
            note = self.note(body)
            self.item["discussions"].append(dict(id="summary", status="comment", notes=[note]))
            return note

        self.forge.post_note.side_effect = post
        token = self.start_review("revision-z")
        snap = self.monitor.show(1, token)
        result = self.monitor.complete(1, "revision-z", token, snap["threads_at"])
        self.assertEqual(result["completion_note_id"], "007")
        self.forge.post_note.assert_called_once()
        iid, body = self.forge.post_note.call_args.args
        self.assertEqual(iid, 1)
        self.assertTrue(body.startswith("Project summary\n\n<!-- ori-mr-report:"))
        self.assertTrue(body.endswith(completion_marker(self.version)))
        resumed = Review(self.forge, self.db, self.messages)
        self.assertEqual(resumed.show(1)["reason"], "reviewed")
        self.item["version"] = dict(self.version, id="revision-a", head="next")
        claim = resumed.start(1, "revision-a")
        self.assertEqual(claim["action"], "incremental_review")
        self.assertEqual(claim["previous_version"], self.version)

    def test_changing_either_side_invalidates_the_pin_and_forces_full_review(self):
        last = dict(kind="reviewed", version=self.version)
        token = self.monitor.start(1)["token"]
        for field in ("source_repository", "target_repository", "source_branch", "target_branch"):
            with self.subTest(field=field):
                changed = dict(self.version, **{field: "different"})
                self.item["version"] = changed
                with self.assertRaisesRegex(ValueError, "version changed"):
                    self.monitor.show(1, token)
                self.assertNotEqual(completion_marker(changed), completion_marker(self.version))
                self.item["version"] = dict(changed, id="revision-2")
                self.assertFalse(mr_plan.can_review_incrementally(last, self.item))

    def start_review(self, version=None):
        token = self.monitor.start(1, version)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("README.md", "README.md")]):
            plan = self.monitor.review_passes(1, token, scope="standard")
        for role in plan["required"]:
            submit(self.monitor, 1, token, role=role, agent=role, findings=[],
                   coverage=dict(reviewed=["README.md"]))
        self.at = self.monitor.show(1, token)["discussion_at"]
        return token

    def test_lost_response_recovers_the_marked_root_only_once(self):
        def lose(iid, version, finding):
            self.assertEqual(version, self.version)
            self.assertTrue(finding["body"].startswith("Project finding\n\n"))
            self.item["discussions"].append(
                dict(id="thread", status="open", notes=[self.note(finding["body"])]))
            raise TimeoutError

        self.forge.create_thread.side_effect = lose
        token = self.start_review()
        payload = {"finding": {"body": "Evidence"}}
        with self.assertRaises(TimeoutError):
            transport(self.monitor, 1, token, self.at, payload)
        resumed = Review(self.forge, self.db, self.messages)
        receipt = transport(resumed, 1, token, self.at, payload)
        self.assertEqual(receipt, dict(iid=1, discussion="thread", root_note="007"))
        self.forge.create_thread.assert_called_once()
        thread, = resumed.show(1, token)["discussions"]
        self.assertTrue(thread["agent_created"])
        self.forge.reply.return_value = self.note("unrelated reply")
        with self.assertRaisesRegex(ValueError, "confirm the reply"):
            resumed.update_thread(1, token, "thread", "reply", seen_at=thread["seen_at"])

    def test_pending_marker_cannot_be_replayed_on_a_fork_with_identical_refs(self):
        token = self.start_review()
        self.forge.create_thread.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            transport(self.monitor, 1, token, self.at, {"finding": {"body": "Evidence"}})
        pending, = self.monitor.show(1)["pending_publications"]
        self.monitor.release(1, token)
        self.item["version"] = dict(self.version, source_repository="host/another-fork")
        token = self.start_review()
        with self.assertRaisesRegex(ValueError, "unknown finding marker"):
            transport(self.monitor, 1, token, self.at, {"retry": pending["marker"]})
        self.forge.create_thread.assert_called_once()

    def test_wrong_position_cannot_confirm_publication(self):
        def move(iid, version, finding):
            misplaced = dict(self.note(finding["body"]), position=dict(new_line=8))
            return dict(id="thread", status="open", notes=[misplaced])

        self.forge.create_thread.side_effect = move
        token = self.start_review()
        with self.assertRaisesRegex(ValueError, "confirm the marked finding"):
            transport(self.monitor, 1, token, self.at, {"finding": {"body": "Evidence"}})
        snap = self.monitor.show(1, token)
        self.assertEqual(len(snap["pending_publications"]), 1)
        self.assertFalse(snap["outstanding_agent_threads"])

    def test_reject_incompatible_database_without_writing(self):
        with self.db:
            self.db.execute("PRAGMA user_version=1")
            self.db.execute("INSERT INTO initialized VALUES ('saved')")
        with self.assertRaisesRegex(CheckError, "unsupported journal schema 1"):
            database.ensure(self.db, "app", create=True)
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT scope FROM initialized").fetchall(), [("saved",)])
