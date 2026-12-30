"""Exercise author commands with isolated review and issue journals."""

import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

import ori.mr.state as mr_journal
from ori import cli as ori_cli
from ori.journal import database, query
from ori.journal import store as journal
from ori.mr.fix import Author
from ori.mr.forge import bind
from ori.mr.review.messages import signature
from ori.project.registry import LocalProject, Registry
from tests.cli.test_mr_monitor import FakeGitLab, note, register_thread
from tests.fixture_projects import fixture


class AuthorTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home, XDG_CONFIG_HOME=home))
        self.api = FakeGitLab()
        forge = self.enterContext(patch("ori.mr.fix.mr_forge", wraps=bind))
        forge.open_forge.return_value = (fixture("driver"), self.api)
        self.pin = self.enterContext(patch("ori.project.sources.pin",
                                     return_value={"base": "main"}))
        self.db = self.enterContext(mr_journal.writer("driver"))
        self.author = Author(self.api, self.db)
        self.url = "https://git.example/group/driver/-/merge_requests/1"
        self.notes = [note(1, 1, resolvable=True, resolved=False)]
        self.item = self.api.add(1, author=dict(id=1), web_url=self.url, target_tip="parent",
                                 target_branch="stack", discussions=[
                                     dict(id="one", status="open", notes=self.notes),
                                 ])
        register_thread(self.author, 1, "one", 1)

    def cli(self, action, *args, body="Guarded at entry.", status="PASS"):
        command = ori_cli.parse_args(["mr", "fix", action, "1", *args, "--json"])
        with patch("sys.stdin", io.StringIO(body)):
            result = ori_cli.execute(command)
        self.assertEqual(result["status"], status, result)
        return result

    def snapshot(self):
        return self.cli("threads")["threads"][0]["snapshot"]

    def save(self, *, base="main", **changes):
        mr = dict(mr=self.url, thread="one", head="b")
        issue = dict(path="driver.c", title="Lost update", description="Race at entry.")
        return journal.add("driver", base, issue, "normal",
                           "Reproduces on main.", mr={**mr, **changes})["id"]

    def test_inventory_does_not_claim_or_expose_human_feedback(self):
        signed = "Looks broken.\n\n" + signature([])
        self.item["discussions"].extend([
            dict(id="human", status="open", notes=[note(2, 2, body=signed)]),
            dict(id="manual", status="open", notes=[note(3, 1)]),
            dict(id="unknown", status="open", notes=[note(4, 1, body=signed)]),
            dict(id="mixed", status="open", notes=[note(5, 1), note(6, 2)]),
            dict(id="done", status="resolved", notes=[note(7, 1)]),
            dict(id="changed", status="open", notes=[note(8, 1)]),
        ])
        for tid, root in (("mixed", 5), ("done", 7), ("changed", 9), ("missing", 10)):
            register_thread(self.author, 1, tid, root)
        file = database.path("driver")
        saved = file.read_bytes()
        before = list(self.db.iterdump())
        result = self.cli("threads")
        self.assertEqual([t["id"] for t in result["threads"]], ["one"])
        self.assertEqual(set(result["blocked"]), {"mixed", "unknown", "changed", "missing"})
        self.assertEqual(result["version"]["target_branch"], "stack")
        self.assertEqual(result["language"], "en")
        self.assertEqual(list(self.db.iterdump()), before)
        self.assertFalse(self.author.state.lock_dir.exists())
        self.assertEqual(file.read_bytes(), saved)
        self.assertFalse(self.db.execute("SELECT 1 FROM observations").fetchone())
        for tid in ("mixed", "unknown", "human", "manual", "done"):
            self.cli("decline", tid, "--snapshot", self.snapshot(), status="FAIL")

    def test_requires_an_open_own_request_and_live_revision(self):
        for change in (dict(author=dict(id=2)), dict(state="closed"), dict(version=None)):
            with self.subTest(change=change), patch.dict(self.item, change):
                self.cli("threads", status="FAIL")

    def test_stale_plan_and_active_review_cannot_write(self):
        args = ("one", "--snapshot", self.snapshot())
        for changed in (dict(target_tip="next"), dict(draft=True),
                        dict(version={**self.item["version"], "head": "new"})):
            with patch.dict(self.item, changed):
                self.cli("decline", *args, status="FAIL")
        with patch.dict(self.notes[0], body="edited"):
            self.cli("decline", *args, status="FAIL")
        with self.db:
            plan = dict(worker="review", action="full_review", started_at=1,
                        version=self.item["version"])
            self.db.execute("INSERT INTO claims VALUES (?, 1, 'busy', 9999999999, ?)",
                            (self.author.scope, json.dumps(plan)))
        result = self.cli("decline", *args, status="FAIL")
        self.assertIn("reviewer is active", result["errors"][0])
        self.assertEqual(len(self.notes), 1)

    def test_reply_waits_for_the_same_remote_review_in_another_project(self):
        args = ("one", "--snapshot", self.snapshot())
        with mr_journal.writer("other") as db:
            with db:
                plan = dict(worker="review", action="full_review", started_at=1,
                            version=self.item["version"])
                db.execute("INSERT INTO claims VALUES (?, 1, 'busy', 9999999999, ?)",
                           (self.author.scope, json.dumps(plan)))
            self.assertTrue(self.cli("threads")["review_active"])
            with mr_journal.reader("empty") as empty:
                self.assertTrue(mr_journal.ReviewJournal(empty, self.author.scope)
                                .active_elsewhere(1))
            result = self.cli("decline", *args, status="FAIL")
            self.assertIn("reviewer is active", result["errors"][0])
            self.assertEqual(len(self.notes), 1)
            with db:
                db.execute("UPDATE claims SET expires=0, token=NULL")
            self.assertFalse(self.cli("threads")["review_active"])
            self.cli("decline", *args)
            self.assertEqual(len(self.notes), 2)

    def test_unselected_reply_requires_interactive_approval_path(self):
        snapshot = self.cli("threads")
        args = ("one", "--snapshot", snapshot["threads"][0]["snapshot"])
        self.cli("threads", "--autofix", status="FAIL")
        self.cli("decline", *args, "--autofix", status="FAIL")
        with patch("ori.mr.fix.author.assignment", return_value=(1, snapshot)):
            result = self.cli("decline", *args, status="FAIL")
            self.assertIn("autofix disabled", result["errors"][0])
        self.assertEqual(len(self.notes), 1)
        self.cli("decline", *args)
        self.assertEqual(len(self.notes), 2)

    def test_autofix_cannot_reply_to_a_freshly_inspected_draft(self):
        enabled = LocalProject(self.api.repo, autofix=True,
                               autofix_requests=frozenset({(self.api.scope, 1)}))
        pin = self.cli("threads")
        self.item["draft"] = True
        with patch("ori.project.registry.load", return_value=Registry({"driver": enabled})):
            fresh = self.cli("threads", "--autofix")
            self.assertEqual(fresh["fix_snapshot"], pin["fix_snapshot"])
            args = ("one", "--snapshot", fresh["threads"][0]["snapshot"])
            for action, extra in (("decline", ()), ("defer", ("--finding", self.save()))):
                result = self.cli(action, *args, *extra, "--autofix", status="FAIL")
                self.assertIn("ready request", result["errors"][0])
                with patch("ori.mr.fix.author.assignment", return_value=(1, pin)):
                    result = self.cli(action, *args, *extra, status="FAIL")
                    self.assertIn("ready request", result["errors"][0])
            self.assertEqual(len(self.notes), 1)
            self.assertEqual(self.item["discussions"][0]["status"], "open")
            self.cli("decline", *args)
            self.assertEqual(len(self.notes), 2)

    def test_project_pause_after_autofix_reply_prevents_resolution(self):
        args = ("one", "--snapshot", self.snapshot(), "--finding", self.save(), "--autofix")
        enabled = LocalProject(self.api.repo, autofix=True,
                               autofix_requests=frozenset({(self.api.scope, 1)}))
        post = self.api.reply
        current = {"driver": enabled}

        def pause(*args):
            current["driver"] = replace(enabled, autofix=False)
            return post(*args)

        with (patch("ori.project.registry.load", return_value=Registry(current)),
              patch.object(self.api, "reply", pause)):
            result = self.cli("defer", *args, status="FAIL")
        self.assertIn("autofix disabled", result["errors"][0])
        self.assertEqual(len(self.notes), 2)
        self.assertEqual(self.item["discussions"][0]["status"], "open")

    def test_decline_retries_only_the_identical_reply_and_never_resolves(self):
        args = ("one", "--snapshot", self.snapshot())
        for text in ("", signature([]), "<!-- ori-mr-author:bad -->"):
            self.cli("decline", *args, body=text, status="FAIL")
        result = self.cli("decline", *args)
        self.assertFalse(result["resolved"])
        self.assertEqual(self.cli("decline", *args), result)
        self.cli("decline", *args, body="Other reasoning", status="FAIL")
        self.assertEqual(len(self.notes), 2)
        self.assertIn(signature([]), self.notes[1]["body"])
        self.assertEqual(self.item["discussions"][0]["status"], "open")

    def test_defer_refuses_unrelated_or_inactive_evidence(self):
        args = ("one", "--snapshot", self.snapshot(), "--finding")
        self.cli("defer", *args, "", status="FAIL")
        self.cli("defer", *args, "F-9999", status="FAIL")
        for changed in (dict(thread="other"), dict(mr=self.url + "0"), dict(head="old")):
            identity = self.save(**changed)
            self.cli("defer", *args, identity, status="FAIL")
        self.assertEqual(len(self.notes), 1)

    def test_defer_rechecks_base_and_assessment(self):
        identity = self.save()
        args = ("one", "--snapshot", self.snapshot(), "--finding", identity)
        self.pin.return_value = {"base": "advanced"}
        self.cli("defer", *args, status="FAIL")
        self.pin.return_value = {"base": "main"}
        for action in ("rejected", "close"):
            with database.connect("driver", write=True) as db:
                if action == "close":
                    journal.transition(db, identity, action, "No longer relevant.")
                else:
                    journal.assess(db, "O-1", action, "No longer relevant.")
            self.cli("defer", *args, status="FAIL")
        self.assertEqual(len(self.notes), 1)

    def test_defer_after_registered_base_moves_requires_fresh_evidence(self):
        identity = self.save()
        args = ("one", "--snapshot", self.snapshot(), "--finding", identity)
        self.pin.return_value = {"base": "advanced"}
        self.cli("defer", *args, status="FAIL")
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(self.save(base="advanced"), identity)
        self.assertEqual(self.save(base="advanced"), identity)
        self.assertTrue(self.cli("defer", *args)["resolved"])
        item, = query.select([identity], project="driver")
        self.assertEqual([n["base"] for n in item["observations"]],
                         ["main", "advanced"])

    def test_interrupted_defer_across_push_reuses_reply_only_after_recheck(self):
        identity = self.save()
        original = self.snapshot()
        args = ("one", "--snapshot", original, "--finding", identity)
        with patch.object(self.api, "resolve", side_effect=TimeoutError):
            self.cli("defer", *args, status="BLOCKED")
        self.item["version"].update(id=21, head="new")
        fresh = ("one", "--snapshot", self.snapshot(), "--finding", identity)
        self.cli("defer", *fresh, status="FAIL")
        self.assertEqual(self.save(head="new"), identity)
        self.cli("defer", *args, status="FAIL")
        result = self.cli("defer", *fresh)
        self.assertTrue(result["resolved"])
        self.assertEqual(len(self.notes), 2)
        self.assertEqual(result["reply"], self.notes[-1]["id"])

    def test_defer_can_finish_an_interrupted_reply_once(self):
        identity = self.save()
        args = ("one", "--snapshot", self.snapshot(), "--finding", identity)
        with patch.object(self.api, "resolve", side_effect=TimeoutError):
            self.cli("defer", *args, status="BLOCKED")
        self.assertEqual(len(self.notes), 2)
        self.assertNotIn(identity, self.notes[-1]["body"])
        result = self.cli("defer", "one", "--snapshot", self.snapshot(),
                          "--finding", "driver:" + identity)
        self.assertEqual(result["finding"], identity)
        self.assertTrue(result["resolved"])
        self.assertEqual(len(self.notes), 2)
        self.assertFalse(self.cli("threads")["threads"])
        self.assertEqual(query.select([identity], project="driver")[0]["status"], "open")

    def test_human_reply_before_resolution_stops_deferral(self):
        args = ("one", "--snapshot", self.snapshot(), "--finding", self.save())
        post = self.api.reply

        def concurrent(*args):
            response = post(*args)
            self.notes.append(note(42, 2))
            return response

        with patch.object(self.api, "reply", concurrent):
            self.cli("defer", *args, status="FAIL")
        self.assertEqual(self.item["discussions"][0]["status"], "open")
        self.assertFalse(self.cli("threads")["threads"])
        self.assertEqual(len(self.notes), 3)
