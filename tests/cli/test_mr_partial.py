"""Private observations, publication recovery and completion across review workers."""

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.agents.kimi import session
from ori.common.git import CheckError
from ori.investigation import journal as private
from ori.journal import database, query, repair, stats, store
from ori.mr.forge import github_threads
from ori.mr.review import plan, publication, tasks, triage, workspace
from ori.mr.review.messages import Messages
from ori.mr.review.session import Review
from tests.cli.mr_database import assess, journal, submit
from tests.cli.test_mr_github import INLINE, MESSAGES, Fixture
from tests.cli.test_mr_monitor import (
    FakeGitLab,
    note,
    ori_monitor,
    queue_view,
    register_thread,
    version,
)
from tests.fixture_projects import fixture

OBSERVATION = dict(location="a.c:4", cause="lag ignored", trigger="read", effect="stale data",
                   evidence=["base:a.c:4 checks lag", "head:a.c:4 omits the check"])
DRAFT = dict(finding=dict(priority="high", body="A stale read can escape."))


class PartialReview(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home)))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home)))
        self.api = FakeGitLab()
        self.item = self.api.add(1)
        changes = [("a.c", "a.c")]
        self.enterContext(patch("ori.mr.review.passes.changed_files", return_value=changes))
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        self.access = self.issue()

    def start(self):
        self.db = self.enterContext(journal(self.home / "journal"))
        self.review = ori_monitor(self.api, self.db)
        claim = self.review.start(1)
        self.token = claim["token"]
        return claim

    def issue(self):
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        result = {}
        self.files = {}
        for task in batch["tasks"]:
            prompt = Path(task["prompt"]).read_text()
            data = json.loads(prompt.split("## Review evidence\n\n")[1].split("\n\n## Expected")[0])
            path = Path(data["assignment_file"])
            self.files[task["slot"]] = path
            assignment = json.loads(path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(assignment["role"], "reviewer")
            self.assertNotIn("database", assignment)
            self.assertNotIn(self.token, path.read_text())
            result[task["slot"]] = path
        return result

    def request(self, path, *args, **kwargs):
        with private.access(path) as grant:
            self.assertEqual(grant["role"], "reviewer")
            return workspace.request(path.parent, *args, **kwargs)

    def confirm(self, candidate="O-1", draft=DRAFT):
        assess(self.review, self.token)
        snap = self.review.show(1, self.token)
        return publication.confirm(self.review, 1, self.token, snap["discussion_at"], candidate,
                                   "Compared base and head.", draft)

    def cli(self, path, *args, finding=None, expected=0):
        binary = Path(__file__).resolve().parents[2] / "bin/ori"
        result = subprocess.run(
            [sys.executable, "-B", binary, "journal", "--assignment", path,
             *args, "--json"],
            cwd=self.home, env=dict(os.environ, XDG_STATE_HOME=str(self.home / "other")),
            input=json.dumps(finding), text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertFalse((self.home / "other").exists())
        return json.loads(result.stdout)

    def record_triage(self, task):
        return triage.record(self.review, 1, self.token, task["attempt"],
                             "/root/" + task["dispatch"]["task_name"])

    def triage(self):
        return triage.prepare(self.review, 1, self.token, fixture("app"))

    def test_empty_selection_and_independent_prompt(self):
        with patch("ori.mr.review.triage.planner.issue") as issue:
            self.assertNotIn("task", self.triage())
            issue.assert_not_called()
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="standard")
        request = "Verify ordering.\nKeep this wording."
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"),
                              dict(instructions=request, intent="My preferred outcome"))
        task = next(t for t in batch["tasks"] if t["role"] == "code")
        key = self.cli(task["assignment"], "add", finding=OBSERVATION)["id"]
        submit(self.review, 1, self.token, role="code", ids=[key], agent="private-reviewer",
               models=["private-model"], coverage=dict(reviewed=["a.c"]))
        pos = dict(new_path="a.c", new_line=4, base_sha="a", head_sha="b")
        self.item["discussions"].append(dict(id="match", status="open",
                                             notes=[note(1, 2, position=pos)]))
        task = self.triage()["task"]
        self.assertEqual(self.triage(), dict(next_action="wait", task=task))
        self.assertEqual(task["dispatch"]["fork_turns"], "none")
        self.assertEqual(task["dispatch"]["model"], "gpt-6.3-astra")
        self.assertEqual(task["dispatch"]["reasoning_effort"], "xhigh")
        prompt = Path(task["prompt"]).read_text()
        self.assertIn(json.dumps(request), prompt)
        context = json.loads(prompt.splitlines()[-1])
        self.assertEqual(context["discussions"][0]["notes"][0]["position"],
                         dict(new_path="a.c", new_line=4, base="a", head="b"))
        self.assertIn("page 1 of --remaining", prompt)
        self.assertIn(json.dumps(self.item["version"]), prompt)
        grant = task["assignment"]
        snapshot = self.cli(grant, "show")
        self.assertEqual(snapshot["items"][0]["evidence"], OBSERVATION["evidence"])
        for secret in ("private-reviewer", "private-model", "My preferred outcome", self.token):
            self.assertNotIn(secret, prompt + json.dumps(snapshot))
        self.cli(grant, "add", finding=OBSERVATION, expected=1)
        self.cli(grant, "assess", "O-1", "confirmed", "--reason", "No attribution", expected=1)
        self.cli(grant, "assess", "O-1", "confirmed", "--reason", "Missing guard",
                 "--attribution", "introduced", "--evidence", "head:a.c:4")
        measured = dict(model="reviewer-model", tokens={"input_tokens": 72}, execution_seconds=1)
        with (patch.object(triage.runs, "turn_usage", return_value=measured) as lookup,
              self.assertRaisesRegex(ValueError, "independent agent")):
            triage.record(self.review, 1, self.token, task["attempt"], "private-reviewer")
        lookup.assert_called_once_with(task["coordinator"], "private-reviewer")
        usage, seconds = self.db.execute(
            "SELECT usage,execution_seconds FROM attempts WHERE id=?", (task["attempt"],)
        ).fetchone()
        self.assertNotIn("tokens", json.loads(usage))
        self.assertNotEqual(json.loads(usage).get("model"), "reviewer-model")
        self.assertIsNone(seconds)
        self.assertFalse(Path(grant).exists())
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_github_assessor_sees_original_and_mapped_lines(self):
        api = Fixture()
        raw = api.api("pulls/1/comments", payload=dict(
            path="a.c", line=4, side="RIGHT", body="Check the guard.", commit_id="old",
        ))
        raw["line"] = 12
        thread = dict(id="mapped", status="open", notes=[github_threads.comment(raw)])
        item = dict(self.item, discussions=[thread])
        prompt = triage.prompt(self.review, fixture("app"), item, {}, self.home / "grant")
        context = json.loads(prompt.splitlines()[-1])
        mapped, = context["discussions"][0]["notes"]
        self.assertEqual((mapped["position"]["line"], mapped["current_line"]), (4, 12))

    def test_assessor_path_cannot_reuse_a_reviewer_recorded_by_id(self):
        key = self.request(self.access["code"], "add", finding=OBSERVATION)["id"]
        self.record("code", key)
        task = self.triage()["task"]
        with patch.object(triage.runs, "dispatched_child", return_value="code") as resolve:
            with self.assertRaisesRegex(ValueError, "independent agent"):
                triage.record(self.review, 1, self.token, task["attempt"], "/root/code_child")
        resolve.assert_called_once_with(task["coordinator"], "/root/code_child",
                                        task["dispatch"]["task_name"], verify=True)
        self.assertFalse(Path(task["assignment"]).exists())

    def test_unavailable_child_lookup_cannot_authorize_an_unmatched_assessor(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        with patch.object(triage.threads, "current_thread", return_value="parent"):
            task = self.triage()["task"]
        self.cli(task["assignment"], "assess", "O-1", "rejected",
                 "--reason", "guard present", "--evidence", "head:a.c:1")
        with patch.object(triage.runs.state, "reader", side_effect=sqlite3.Error):
            with self.assertRaisesRegex(ValueError, "independent agent"):
                triage.record(self.review, 1, self.token, task["attempt"], "/root/code_other")
        self.assertFalse(Path(task["assignment"]).exists())
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_retry_after_child_lookup_failure_keeps_the_same_assessment(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        with patch.object(triage.threads, "current_thread", return_value="parent"):
            task = self.triage()["task"]
        selector = "abb24245-f2ff-4246-829b-e27a955fa7d9"
        self.cli(task["assignment"], "assess", "O-1", "rejected",
                 "--reason", "guard present", "--evidence", "head:a.c:1")
        with patch.object(triage.runs.state, "reader", side_effect=sqlite3.Error):
            with self.assertRaisesRegex(ValueError, "issued child"):
                triage.record(self.review, 1, self.token, task["attempt"], selector[:10])
            with self.assertRaisesRegex(CheckError, "cannot verify"):
                triage.record(self.review, 1, self.token, task["attempt"], selector)
        self.assertTrue(Path(task["assignment"]).exists())
        self.assertEqual(self.triage()["task"]["attempt"], task["attempt"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM assessments").fetchone()[0], 0)
        with patch.object(triage.runs, "dispatched_child", return_value=selector):
            triage.record(self.review, 1, self.token, task["attempt"], selector)
        self.assertFalse(Path(task["assignment"]).exists())
        self.assertEqual(self.db.execute("SELECT count(*) FROM assessments").fetchone()[0], 1)

    def test_malformed_assessor_selectors_cannot_bypass_an_unavailable_lookup(self):
        with patch.object(triage.runs.state, "reader", side_effect=sqlite3.Error):
            for value in ("assessor", "abcde123-1234", "triage_123"):
                with self.assertRaises(ValueError):
                    triage.runs.dispatched_child("parent", value, "triage_123", verify=True)
            path = "/root/triage_123"
            self.assertEqual(triage.runs.dispatched_child("parent", path, "triage_123",
                                                         verify=True), path)

    def test_record_uses_model_from_the_issuing_coordinator(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        with patch.object(triage.threads, "current_thread", return_value="parent"):
            task = self.triage()["task"]
        self.cli(task["assignment"], "assess", "O-1", "rejected",
                 "--reason", "guard present", "--evidence", "head:a.c:1")
        selector = "abb24245-f2ff-4246-829b-e27a955fa7d9"

        def turn(owner, agent):
            if (owner, agent) == ("parent", selector):
                return "completed", "other"

        with (
            patch.object(triage.threads, "current_thread", return_value=None),
            patch.object(triage.runs, "dispatched_child", return_value=selector),
            patch.object(triage.runs, "reviewer_turn", side_effect=turn),
            self.assertRaisesRegex(ValueError, "independent agent"),
        ):
            triage.record(self.review, 1, self.token, task["attempt"], selector)
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_release_preserves_a_reroute_seen_before_identity_lookup_failed(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        task = self.triage()["task"]
        self.cli(task["assignment"], "assess", "O-1", "rejected",
                 "--reason", "guard present", "--evidence", "head:a.c:1")
        selector = "abb24245-f2ff-4246-829b-e27a955fa7d9"
        with (
            patch.object(triage.runs, "reviewer_turn", return_value=("completed", "other")),
            patch.object(triage.runs, "dispatched_child", side_effect=triage.runs.ChildUnavailable),
            self.assertRaises(triage.runs.ChildUnavailable),
        ):
            triage.record(self.review, 1, self.token, task["attempt"], selector)
        with (patch.object(triage.runs, "reviewer_turn", return_value=None),
              patch.object(triage.runs, "dispatched_child", return_value=selector)):
            self.review.release(1, self.token)
        self.start()
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_reroute_does_not_inherit_measurements_from_a_later_turn(self):
        task = dict(coordinator="parent", dispatch=dict(model="assigned"),
                    unverified_model="rerouted")
        measured = dict(model="assigned", execution_seconds=10, tokens={"output_tokens": 100})
        with patch.object(triage.runs, "turn_usage", return_value=measured):
            self.assertEqual(triage.issued_usage(task, "child"), {"model": "rerouted"})

    def test_release_skips_checkpoints_from_a_rerouted_assessor(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        task = self.triage()["task"]
        self.cli(task["assignment"], "assess", "O-1", "rejected",
                 "--reason", "guard present", "--evidence", "head:a.c:1")
        path = "/root/" + task["dispatch"]["task_name"]
        with patch.object(triage.runs, "reviewer_turn", side_effect=lambda _, name:
                          ("completed", "other") if name == path else None):
            self.review.release(1, self.token)
        self.assertFalse(Path(task["assignment"]).exists())
        self.start()
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_missing_assessor_directory_does_not_block_reassignment(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        task = self.triage()["task"]
        shutil.rmtree(Path(task["assignment"]).parent)
        self.review.interrupt(1, self.token, task["attempt"])
        first = task["assignment"]
        task = self.triage()["task"]
        shutil.rmtree(Path(task["assignment"]).parent)
        result = self.review.release(1, self.token)
        self.assertIn("triage", result["checkpoint_errors"])
        warnings = self.start()["review_plan"]["recovery_warnings"]
        self.assertEqual([w["assignment"] for w in warnings], [first, task["assignment"]])
        for path in (first, task["assignment"]):
            diagnostic = Path(path).parent.parent / (Path(path).stem + ".errors.json")
            self.assertTrue(diagnostic.exists())
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_duplicate_chain_leaves_the_last_observation_editable(self):
        for cause in ("one", "two", "three"):
            self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause=cause))
        task = self.triage()["task"]
        grant = task["assignment"]
        args = ("--reason", "same path", "--evidence", "head:a.c:4")
        self.cli(grant, "assess", "O-1", "confirmed", "--attribution", "introduced", *args)
        self.cli(grant, "assess", "O-2", "duplicate", "--duplicate-of", "O-1", *args)
        self.cli(grant, "assess", "O-3", "duplicate", "--duplicate-of", "O-2", *args, expected=1)
        remaining, = self.cli(grant, "list", "--remaining")["items"]
        self.assertEqual(remaining["id"], "O-3")
        self.cli(grant, "assess", "O-3", "duplicate", "--duplicate-of", "O-1", *args)
        self.record_triage(task)

    def test_project_and_review_can_choose_different_duplicate_primaries(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        assess(self.review, self.token)
        self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause="second"))
        task = self.triage()["task"]
        with self.db:
            store.assess(self.db, "O-1", "duplicate", "updated evidence", duplicate_of="O-2")
        self.cli(task["assignment"], "assess", "O-2", "duplicate", "--duplicate-of", "O-1",
                 "--reason", "same path", "--evidence", "head:a.c:4")
        result = self.record_triage(task)
        self.assertEqual(result["assessments"]["O-2"]["duplicate_of"], "O-1")
        self.assertNotIn("task", self.triage())
        self.assertTrue(store.duplicate_cycle(self.db, 2, 1))
        self.assertFalse(store.duplicate_cycle(self.db, 1, 2))

    def test_rejection_on_a_new_head_keeps_the_registered_branch_repair(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        assess(self.review, self.token)
        with patch.object(database, "path", return_value=self.home / "journal"):
            with database.connect("app", write=True) as db:
                store.assess(db, "O-1", "confirmed", "Verified on main", priority="high")
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="fixed-only-on-pr")
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        outcome = assess(self.review, self.token, {"O-1": dict(verdict="rejected")})
        self.assertEqual(outcome["assessments"]["O-1"]["verdict"], "rejected")
        with patch("ori.journal.database.path", return_value=self.home / "journal"):
            item, = query.select(["a.c"], project="app", repair=True)
        evidence, = repair.finding(item)["observations"]
        self.assertEqual(evidence["assessment"]["reason"], "Verified on main")

    def test_duplicate_reference_and_primary_reversal_after_push(self):
        for cause in ("one", "two"):
            self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause=cause))
        assess(self.review, self.token, {"O-2": dict(verdict="duplicate", duplicate_of="O-1")})
        self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause="three"))
        task = self.triage()["task"]
        args = ("--reason", "same path", "--evidence", "head:a.c:4")
        self.cli(task["assignment"], "assess", "O-3", "duplicate", "--duplicate-of", "O-2",
                 *args, expected=1)
        self.cli(task["assignment"], "assess", "O-3", "rejected", *args)
        self.record_triage(task)
        self.item["version"] = version(21, head="next")
        self.review.release(1, self.token)
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        result = assess(self.review, self.token,
                        {"O-1": dict(verdict="duplicate", duplicate_of="O-2")})
        self.assertEqual(result["assessments"]["O-1"]["duplicate_of"], "O-2")
        self.assertEqual(result["assessments"]["O-2"]["verdict"], "confirmed")
        self.item["version"] = version(22, head="later")
        self.review.release(1, self.token)
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        grant = self.triage()["task"]["assignment"]
        self.cli(grant, "assess", "O-1", "confirmed", "--attribution", "introduced", *args)
        self.cli(grant, "assess", "O-2", "duplicate", "--duplicate-of", "O-1", *args)
        self.review.release(1, self.token)
        saved = self.review.state.current_claim(1)[1]["passes"]
        self.assertEqual(saved["assessments"]["O-2"]["duplicate_of"], "O-1")

    def test_interrupted_assessor_recovers_only_unfinished_observations(self):
        for cause in ("one", "two", "three"):
            self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause=cause))
        task = self.triage()["task"]
        grant = task["assignment"]
        self.cli(grant, "assess", "O-1", "rejected", "--reason", "guard present",
                 "--evidence", "head:a.c:1")
        self.cli(grant, "assess", "O-2", "confirmed", "--reason", "same path",
                 "--attribution", "introduced", "--evidence", "head:a.c:4",
                 "--discussion", "mistyped", expected=1)
        with self.assertRaisesRegex(ValueError, "remaining"):
            self.record_triage(task)
        self.review.interrupt(1, self.token, task["attempt"])
        self.assertFalse(Path(grant).exists())
        retry = self.triage()["task"]
        self.assertEqual(retry["versions"], ["O-2", "O-3"])
        grant = retry["assignment"]
        self.assertNotIn("guard present", json.dumps(self.cli(grant, "show")))
        self.cli(grant, "assess", "O-1", "pending", "--reason", "reference", expected=1)
        self.cli(grant, "assess", "O-2", "confirmed", "--reason", "reachable",
                 "--attribution", "introduced", "--evidence", "head:a.c:3")
        self.review.release(1, self.token)
        self.start()
        last = self.triage()["task"]
        self.assertEqual(last["versions"], ["O-3"])
        with self.assertRaisesRegex(ValueError, "stale"):
            triage.record(self.review, 1, self.token, retry["attempt"], "expired")
        self.assertEqual(self.db.execute("SELECT count(*) FROM assessments").fetchone()[0], 2)

    def test_assessment_is_required_and_public_policy_cannot_relabel_a_defect(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        snap = self.review.show(1, self.token)

        def confirm(payload):
            publication.confirm(self.review, 1, self.token, snap["discussion_at"], "O-1",
                                "Allowed", payload)

        with self.assertRaisesRegex(ValueError, "independent confirmation"):
            confirm(DRAFT)
        assess(self.review, self.token, {"O-1": dict(verdict="pending")})
        with self.assertRaisesRegex(ValueError, "independent confirmation"):
            confirm(DRAFT)
        assess(self.review, self.token, {"O-1": dict(attribution="preexisting")})
        self.review.messages = Messages("en", allowed_attributions=["introduced", "worsened"])
        with self.assertRaisesRegex(ValueError, "attribution conflicts"):
            confirm(dict(finding=dict(DRAFT["finding"], attribution="introduced")))
        with self.assertRaisesRegex(ValueError, "public attribution"):
            confirm(DRAFT)
        self.review.decide(1, self.token, {"O-1": dict(status="private", reason="Out of scope")})
        entry = self.review.journal(1)["entries"]["O-1"]["history"][0]
        self.assertEqual(entry["assessment"]["verdict"], "confirmed")
        self.assertEqual(entry["assessment"]["attribution"], "preexisting")
        self.assertEqual(entry["decision"]["status"], "private")
        self.assertEqual(self.item["discussions"], [])

    def test_uncertain_publication_retry_obeys_current_policy(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        assess(self.review, self.token, {"O-1": dict(attribution="preexisting")})
        self.confirm()
        with patch.object(self.api, "create_thread", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publication.publish_ready(self.review, 1, self.token)
        marker = self.review.show(1, self.token)["pending_publications"][0]["marker"]
        self.review.messages = Messages("en", allowed_attributions=["introduced", "worsened"])
        with self.assertRaisesRegex(ValueError, "public attribution"):
            publication.publish_ready(self.review, 1, self.token, retry=marker)
        self.review.messages = Messages("en")
        with self.assertRaisesRegex(ValueError, "language changed"):
            publication.publish_ready(self.review, 1, self.token, retry=marker)
        self.assertEqual(self.item["discussions"], [])

    def test_changed_reference_requeues_its_dependents_and_keeps_other_decisions(self):
        thread = dict(id="human", status="open", notes=[note(1, 2)])
        self.item["discussions"].append(thread)
        self.request(self.access["code"], "add", finding=OBSERVATION)
        args = ("--reason", "same path", "--evidence", "head:a.c:4")
        task = self.triage()["task"]
        self.cli(task["assignment"], "assess", "O-1", "confirmed", "--discussion", "human",
                 "--attribution", "introduced", *args)
        self.record_triage(task)
        for cause in ("another", "unrelated"):
            self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause=cause))
        task = self.triage()["task"]
        self.cli(task["assignment"], "assess", "O-2", "duplicate", "--duplicate-of", "O-1", *args)
        self.cli(task["assignment"], "assess", "O-3", "rejected", *args)
        thread["notes"].append(note(2, 2))
        result = self.record_triage(task)
        self.assertEqual(list(result["assessments"]), ["O-3"])
        self.assertEqual(self.triage()["task"]["versions"], ["O-1", "O-2"])

    def test_triage_can_pin_the_repeat_brief_before_issuing_reviewers(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="standard")
        inputs = dict(instructions="Repeat the ownership analysis.")
        task = triage.prepare(self.review, 1, self.token, fixture("app"), inputs)["task"]
        self.assertIn(inputs["instructions"], Path(task["prompt"]).read_text())
        self.cli(task["assignment"], "assess", "O-1", "rejected", "--reason", "unrelated",
                 "--evidence", "head:a.c:1")
        self.record_triage(task)
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), inputs)
        self.assertEqual(batch["next_action"], "dispatch")

    def test_discussion_changes_during_triage_reopen_only_the_affected_group(self):
        thread = dict(id="human", status="open", notes=[note(1, 2)])
        self.item["discussions"].append(thread)
        for cause in ("one", "two", "three"):
            self.request(self.access["code"], "add", finding=dict(OBSERVATION, cause=cause))
        task = self.triage()["task"]
        grant = task["assignment"]
        args = ("--reason", "same path", "--evidence", "head:a.c:4")
        self.cli(grant, "assess", "O-1", "confirmed", "--discussion", "human",
                 "--attribution", "introduced", *args)
        self.cli(grant, "assess", "O-2", "duplicate", "--duplicate-of", "O-1", *args)
        self.cli(grant, "assess", "O-3", "rejected", *args)
        thread["notes"].append(note(2, 2))
        result = self.record_triage(task)
        self.assertEqual(list(result["assessments"]), ["O-3"])
        self.assertEqual(self.triage()["task"]["versions"], ["O-1", "O-2"])

    def test_cli_writes_only_to_the_assigned_journal(self):
        code = self.files["code"]
        self.assertEqual(self.cli(code, "list")["items"], [])
        saved = self.cli(code, "add", finding=OBSERVATION)
        key = saved["id"]
        self.assertTrue(key.startswith("C-"))
        self.assertEqual(self.cli(code, "add", finding=OBSERVATION), saved)
        self.assertEqual(self.cli(code, "search", "stale")["items"][0]["id"], key)
        self.assertEqual(self.cli(code, "show", key)["items"][0]["finding"], OBSERVATION)
        self.assertEqual(self.cli(self.files["tests"], "list")["items"], [])
        self.assertEqual(self.review.show(1, self.token)["pending_candidates"], ["O-1"])
        self.record("code", key)
        self.cli(code, "add", finding=OBSERVATION, expected=2)

    def test_cli_blocks_missing_inactive_and_invalid_assignments(self):
        code = self.files["code"]
        self.cli(code, "add", finding=dict(OBSERVATION, evidence=[]), expected=2)
        copy = self.home / "copy.grant"
        copy.write_bytes(code.read_bytes())
        self.review.release(1, self.token)
        self.assertFalse(code.exists())
        for path in (code, copy):
            self.cli(path, "add", finding=OBSERVATION, expected=2)
        self.assertFalse(self.review.journal(1)["entries"])
        copy.write_text("{}")
        self.cli(copy, "list", expected=2)
        missing = self.home / "missing.sqlite3"
        copy.write_text(json.dumps(dict(database=str(missing), key="invalid")))
        self.cli(copy, "add", finding=OBSERVATION, expected=2)
        self.assertFalse(missing.exists())

    def test_isolated_observations_survive_loss_of_both_agents(self):
        code = self.access["code"]
        saved = self.request(code, "add", finding=OBSERVATION)
        self.assertEqual(self.request(code, "add", finding=OBSERVATION), saved)
        self.assertEqual(len(self.request(code, "search", "stale")), 1)
        self.assertEqual(self.request(self.access["tests"], "list"), [])
        with self.assertRaises(ValueError):
            self.request(self.access["tests"], "show", saved["id"])
        with self.assertRaises(ValueError):
            self.request(code, "add", finding=dict(OBSERVATION, evidence=[]))
        with self.db:
            self.db.execute("UPDATE claims SET expires=0")
        with patch("time.time", return_value=json.loads(code.read_text())["expires"]):
            with self.assertRaisesRegex(ValueError, "expired"):
                self.request(code, "add", finding=OBSERVATION)
        resumed = self.start()
        self.assertEqual(resumed["pending_candidates"], ["O-1"])
        self.assertEqual(resumed["completed_roles"], [])
        self.assertEqual(resumed["file_coverage"]["reviewed"], 0)
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        self.assertEqual(self.item["discussions"], [])
        fresh = self.issue()
        self.assertEqual(self.request(fresh["code"], "show", "O-1")["finding"], OBSERVATION)
        with self.assertRaises(ValueError):
            self.request(code, "list")
        submit(self.review, 1, self.token, role="code", agent="reviewer", ids=[],
               coverage=dict(reviewed=["a.c"]))
        with self.assertRaises(ValueError):
            self.request(fresh["code"], "add", finding=OBSERVATION)
        self.assertEqual(self.review.show(1, self.token)["pending_candidates"], ["O-1"])

    def publish_batch(self):
        receipt = publication.publish_ready(self.review, 1, self.token)
        self.assertTrue(receipt["note_due"])
        return receipt | publication.publish_ready(self.review, 1, self.token)

    def test_release_preserves_the_model_already_collected_by_show(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        with patch("ori.mr.review.evidence.runs.reviewer_turn", return_value=("running", "seen")):
            self.review.show(1, self.token)
        self.review.release(1, self.token)
        self.assertEqual(self.review.journal(1)["entries"]["O-1"]["models"], ["seen"])

    def test_release_keeps_model_seen_only_during_retry_progress(self):
        self.check_retry_progress(timeout=False)

    def test_release_keeps_retry_model_when_progress_acknowledgement_is_lost(self):
        self.check_retry_progress(timeout=True)

    def check_retry_progress(self, *, timeout):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.review.release(1, self.token, ended_roles=["code", "tests"])
        self.token = self.review.start(1, scheduled=True)["token"]
        self.confirm()
        self.publish_batch()
        self.issue()
        attempt = self.files["code"].stem
        edit = self.api.edit_note

        def lose_reply(*args):
            edit(*args)
            raise TimeoutError

        with patch("ori.mr.review.evidence.runs.reviewer_turn",
                   return_value=("running", "model-retry")):
            if timeout:
                with (patch.object(self.api, "edit_note", side_effect=lose_reply),
                      self.assertRaises(TimeoutError)):
                    publication.publish_ready(self.review, 1, self.token)
            else:
                publication.publish_ready(self.review, 1, self.token)
        self.review.release(1, self.token)
        status, usage = self.db.execute(
            "SELECT status,usage FROM attempts WHERE id=?", (attempt,)
        ).fetchone()
        self.assertEqual((status, json.loads(usage)["models"]), ("paused", ["model-retry"]))

    def test_interrupted_attempt_keeps_models_and_resumed_checks_replace_retry_icons(self):
        def observe(owner, path):
            if path.startswith("/root/code_"):
                return "running", "model-code"
            return "interrupted", "model-tests"

        with patch("ori.mr.review.evidence.runs.reviewer_turn", side_effect=observe):
            self.request(self.access["code"], "add", finding=OBSERVATION)
            self.review.release(1, self.token, ended_roles=["code", "tests"])
        entry = self.review.journal(1)["entries"]["O-1"]
        self.assertEqual(entry["models"], ["model-code"])
        claim = self.review.start(1, scheduled=True)
        self.token = claim["token"]
        self.assertFalse(claim["completed_roles"])
        self.confirm()
        status = self.publish_batch()["status_note"]
        finding, report = [d["notes"][0] for d in self.item["discussions"]]
        self.assertIn("— LLM Codex · `model-code`", finding["body"])
        self.assertNotIn("model-tests", finding["body"])
        self.assertIn("— LLM Codex · `model-code` · `model-tests`", report["body"])
        self.assertIn("| Файлы | ❌ Code · ❌ Tests |", report["body"])
        self.assertIn("| Далее | 🔄 Автоповтор · Code, Tests |", report["body"])
        self.assertEqual(report["body"].count("🔄"), 1)

        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        self.assertTrue(batch["note_due"])
        with patch("ori.mr.review.evidence.runs.reviewer_turn",
                   side_effect=[("running", "model-retry"), None]):
            update = publication.publish_ready(self.review, 1, self.token)
        self.assertEqual(update["status_note"], status)
        self.assertIn("| Файлы | 🔵 Code · ⏳ Tests |", report["body"])
        self.assertNotIn("🔄", report["body"])
        self.record("code")
        self.record("tests")
        self.assertEqual(self.review.show(1, self.token)["next_action"], "reconcile")
        self.assertEqual(len(self.item["discussions"]), 2)

    def test_manual_review_does_not_promise_automatic_retry(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.review.release(1, self.token, ended_roles=["code", "tests"])
        self.token = self.review.start(1, worker="manual")["token"]
        self.confirm()
        self.publish_batch()
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Далее | 🔄 Требуется повтор · Code, Tests |", body)
        self.assertNotIn("Автоповтор", body)

    def test_replaced_revision_retires_only_unedited_owned_progress_on_publication(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.publish_batch()
        self.review.release(1, self.token)
        original = self.item["discussions"][1]["notes"][0]
        before = original["body"]
        foreign = note(102, 2, body=before)
        edited = note(103, 1, body="Human edit\n" + before)
        for row in (foreign, edited):
            self.item["discussions"].append(dict(id=f"note-{row['id']}", status="comment",
                                                 notes=[row]))
        self.item["version"] = version(21, head="later")
        self.assertTrue(self.start()["publication_due"])
        self.assertTrue(self.review.show(1, self.token)["publication_due"])
        self.assertEqual(original["body"], before)
        result = publication.publish_ready(self.review, 1, self.token)
        self.assertEqual(result, dict(retired=[original["id"]]))
        self.assertNotIn(original, [d["notes"][0] for d in self.item["discussions"]])
        self.assertEqual(foreign["body"], before)
        self.assertEqual(edited["body"], "Human edit\n" + before)
        self.assertFalse(self.review.show(1, self.token)["publication_due"])
        self.assertEqual(len(self.item["discussions"]), 3)

    def test_completion_retires_previous_progress_even_without_an_early_flush(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.publish_batch()
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="later")
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        for role in ("code", "tests"):
            submit(self.review, 1, self.token, role=role, agent=role, findings=[],
                                      coverage=dict(reviewed=["a.c"]))
        self.assertEqual(list(self.issue()), ["threads"])
        self.record_threads()
        self.complete()
        thread, = self.item["discussions"]
        self.assertFalse(self.review.show(1)["review_needed"])
        self.assertEqual(thread["status"], "open")

    def test_resume_delivery_without_crediting_unfinished_passes(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.assertEqual(self.confirm()["id"], "O-1")
        self.assertEqual(self.item["discussions"], [])
        self.review.release(1, self.token)
        self.assertTrue(self.start()["publication_due"])
        receipt = self.publish_batch()
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        thread, status = self.item["discussions"]
        self.assertEqual(receipt["discussion"], thread["id"])
        body = status["notes"][0]["body"]
        self.assertIn("| Файлы | ⏳ Code · ⏳ Tests |", body)
        snap = self.review.show(1, self.token)
        self.assertEqual(snap["pending_candidates"], [])
        self.assertIsNone(snap["completion_note_id"])
        self.assertFalse(snap["publication_due"])
        with self.assertRaisesRegex(ValueError, "missing reviewer results"):
            self.review.complete(1, 20, self.token, snap["threads_at"])
        self.assertIsNone(self.review.state.checkpoint(1))
        fresh = self.issue()
        other = dict(OBSERVATION, cause="missing test")
        receipt_id = self.request(fresh["tests"], "add", finding=other)["id"]
        self.record("tests", receipt_id)
        self.confirm("O-2", dict(finding=dict(priority="low", body="Missing test.")))
        second = self.publish_batch()
        self.assertNotEqual(second["status_note"], receipt["status_note"])
        self.assertNotIn(status, self.item["discussions"])
        status = self.item["discussions"][-1]
        self.assertEqual(status["notes"][0]["id"], second["status_note"])
        self.assertIn("| Файлы | ⏳ Code · ✅ Tests |", status["notes"][0]["body"])
        self.assertIn("| Замечания | Открыто 2 · [1](mr/1#note_100) "
                      "[2](mr/1#note_102) |", status["notes"][0]["body"])
        self.assertEqual(len(self.request(fresh["code"], "search", "lag ignored")), 1)
        self.record("code")
        snap = self.review.show(1, self.token)
        end = self.review.complete(1, 20, self.token, snap["threads_at"])
        self.assertIsNone(end["completion_note_id"])
        self.assertEqual([d["status"] for d in self.item["discussions"]], ["open", "open"])
        self.assertFalse(self.review.show(1)["review_needed"])
        history = self.review.journal(1)["entries"]["O-1"]["history"]
        self.assertEqual(history[0]["decision"]["discussion"], thread["id"])
        self.assertEqual(history[0]["decision"]["root_note"], receipt["root_note"])
        self.assertEqual(history[0]["decision"]["reason"], "Compared base and head.")

    def test_full_repeat_on_same_revision_removes_progress_after_full_coverage(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        receipt = self.publish_batch()
        self.review.release(1, self.token)
        token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, token, scope="standard")
        for role in ("code", "tests"):
            submit(self.review, 1, token, role=role, agent=role, findings=[],
                   coverage=dict(reviewed=["a.c"]))
        snap = self.review.show(1, token)
        self.assertFalse(snap["publication_due"])
        end = self.review.complete(1, 20, token, snap["threads_at"])
        self.assertIsNone(end["completion_note_id"])
        thread, = self.item["discussions"]
        self.assertEqual(thread["id"], receipt["discussion"])

    def test_duplicates_cannot_reopen_publication_or_add_another_status(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        receipt = self.publish_batch()
        saved = self.request(self.access["tests"], "add", finding=OBSERVATION)
        with self.assertRaisesRegex(ValueError, "already published"):
            self.confirm("O-2")
        thread = self.review.show(1, self.token)["discussions"][0]
        self.review.decide(1, self.token, {"O-2": dict(
            status="duplicate", discussion=thread["id"], discussion_at=thread["discussion_at"]
        )})
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        submit(self.review, 1, self.token, role="tests", agent="t", ids=[saved["id"]],
               coverage=dict(reviewed=[]))
        update = publication.publish_ready(self.review, 1, self.token)
        self.assertEqual(update["status_note"], receipt["status_note"])
        self.assertEqual(len(self.item["discussions"]), 2)
        self.assertIn("⏳ Code · ✅ Tests", self.item["discussions"][1]["notes"][0]["body"])

    def test_changed_discussion_and_push_invalidate_approval(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.item["discussions"].append(dict(id="other", status="open", notes=[note(1, 2)]))
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            publication.publish_ready(self.review, 1, self.token)
        self.confirm()
        self.item["version"] = version(21, head="next")
        with self.assertRaises(ValueError):
            publication.publish_ready(self.review, 1, self.token)
        self.review.release(1, self.token)
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        self.assertEqual(len(self.item["discussions"]), 1)
        history = self.review.journal(1)["entries"]["O-1"]["history"]
        self.assertEqual([r["decision"]["status"] for r in history], ["confirmed", "pending"])
        self.assertNotIn("assessment", history[1])
        task = self.triage()["task"]
        self.assertEqual(task["versions"], ["O-1"])
        source, = self.cli(task["assignment"], "show")["items"]
        self.assertEqual(source["version"], version(20))

    def test_new_reviewer_model_does_not_change_finding_identity(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        receipt = self.publish_batch()
        saved = self.request(self.access["tests"], "add", finding=OBSERVATION)
        submit(self.review, 1, self.token, role="tests", agent="t", ids=[saved["id"]],
               coverage=dict(reviewed=[]), models=["model-v1"])
        with self.assertRaisesRegex(ValueError, "already published"):
            self.confirm("O-2")
        self.assertEqual(len(self.item["discussions"]), 2)
        original = self.item["discussions"][0]["notes"][0]
        self.assertNotIn("model-v1", original["body"])
        self.assertTrue(self.review.findings.original_root(1, receipt["discussion"], original))

    def test_new_push_recovers_old_receipt_before_carrying_candidates(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        post = self.api.create_thread

        def lose(*args):
            post(*args)
            raise TimeoutError

        with patch.object(self.api, "create_thread", side_effect=lose):
            with self.assertRaises(TimeoutError):
                publication.publish_ready(self.review, 1, self.token)
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="next")
        self.review.show(1)
        thread = self.item["discussions"][0]
        decision = self.review.journal(1)["entries"]["O-1"]["history"][0]["decision"]
        self.assertEqual(decision["status"], "published")
        self.assertEqual(decision["discussion"], thread["id"])
        self.assertFalse(self.start()["pending_publications"])
        plan = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(plan["pending_candidates"], [])
        history = self.review.journal(1)["entries"]["O-1"]["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["decision"]["reason"], "Compared base and head.")
        self.assertEqual(history[0]["decision"]["root_note"], thread["notes"][0]["id"])

    def amend(self, number, **pins):
        self.review.release(1, self.token)
        self.item["version"] = version(number, **pins)
        with patch("ori.mr.review.revision.equivalent", return_value=True):
            return self.start()

    def test_amend_recovers_a_lost_receipt_on_an_intermediate_commit(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.amend(21, head="amended")
        self.confirm()
        post = self.api.create_thread

        def lose(*args):
            post(*args)
            raise TimeoutError

        with (patch.object(self.api, "create_thread", side_effect=lose),
              self.assertRaises(TimeoutError)):
            publication.publish_ready(self.review, 1, self.token)
        resumed = self.amend(22, head="again")
        self.assertEqual(resumed["pending_candidates"], [])
        self.assertEqual(resumed["ready_roles"], ["code", "tests"])
        self.assertEqual(resumed["recheck_threads"], [])
        decision = self.review.journal(1)["entries"]["O-1"]["history"][0]["decision"]
        self.assertEqual(decision["status"], "published")
        self.assertEqual(decision["discussion"], self.item["discussions"][0]["id"])
        self.assertEqual(set(self.issue()), {"code", "tests"})
        self.item["discussions"][0]["notes"].append(note(501, 2))
        rechecks = self.review.show(1, self.token)["recheck_threads"]
        self.assertEqual(rechecks, [decision["discussion"]])

    def test_amended_claim_recovers_a_receipt_visible_only_after_start(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        with patch.object(self.review.findings, "confirm", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publication.publish_ready(self.review, 1, self.token)
        root = self.item["discussions"].pop()
        resumed = self.amend(21, head="amended")
        pending, = resumed["pending_publications"]
        self.assertEqual(pending["version"], version(20))
        self.assertNotIn("ready", resumed["review_plan"]["passes"])
        with self.assertRaisesRegex(ValueError, "pending marker"):
            publication.publish_ready(self.review, 1, self.token, retry=pending["marker"])
        self.item["discussions"].append(root)
        recovered = self.review.show(1, self.token)
        self.assertEqual(recovered["pending_candidates"], [])
        self.assertEqual(recovered["pending_publications"], [])
        decision = self.review.journal(1)["entries"]["O-1"]["history"][0]["decision"]
        self.assertEqual(decision["status"], "published")
        self.assertEqual(decision["discussion"], root["id"])
        self.issue()
        self.record_files()
        self.assertEqual(self.complete()["outcome"], "findings")

    def test_progress_does_not_count_an_invalidated_vote(self):
        access = self.repeat()
        key = self.request(access["tests"], "add", finding=OBSERVATION)["id"]
        self.record("tests", key)
        candidate, = self.review.show(1, self.token)["pending_candidates"]
        self.confirm(candidate, dict(finding=dict(priority="low", body="Other failure.")))
        publication.publish_ready(self.review, 1, self.token)
        old = self.item["discussions"][0]
        self.save_thread(access["threads"], old["id"])
        self.review.interrupt(1, self.token, access["threads"].stem)
        old["notes"].append(note(601, 2, body="New evidence"))
        publication.publish_ready(self.review, 1, self.token)
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Threads |", body)
        self.assertNotIn("| Threads | ✅", body)
        self.assertEqual(self.review.show(1, self.token)["recheck_threads"], [old["id"]])

    def test_observations_keep_their_own_pins_through_amend_and_replacement(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.amend(21, head="rebased", base="advanced")
        self.request(self.issue()["tests"], "add", finding=dict(OBSERVATION, cause="second"))
        self.review.release(1, self.token)
        self.item["version"] = version(22, head="changed")
        self.start()
        carried = self.review.review_passes(1, self.token, scope="standard")["carried_candidates"]
        entries = self.review.journal(1)["entries"]
        for key, pin in (("O-1", version(20)), ("O-2", version(21, "advanced", "rebased"))):
            self.assertEqual(carried[key]["version"], pin)
            original, current = entries[key]["history"]
            self.assertEqual((original["base"], original["head"]), (pin["base"], pin["head"]))
            self.assertEqual(current["head"], "changed")

    def test_reply_receipt_survives_an_amend_before_readback(self):
        self.repeat()
        self.record_files()
        self.record_threads()
        thread = self.item["discussions"][0]
        tid = thread["id"]
        seen = self.review.show(1, self.token)["discussions"][0]["seen_at"]

        def reply():
            return self.review.update_thread(1, self.token, tid, "Still missing.",
                                             model="writer", seen_at=seen)

        sent = reply()
        resumed = self.amend(22, head="amended")
        self.assertEqual(resumed["discussions"][0]["verdict"]["status"], "unchanged")
        # Inventory needs the same journal to identify the equivalent patch.
        with patch.object(database, "connect", return_value=self.db):
            self.assertEqual(queue_view(self.review)["thread_checks"]["verified"], 1)
        self.assertEqual(reply(), sent)
        self.assertEqual(len(thread["notes"]), 2)

    def test_running_role_keeps_its_snapshot_and_validates_its_own_receipts(self):
        saved = self.request(self.access["tests"], "add", finding=OBSERVATION)
        self.record("tests", saved["id"])
        step = self.review.show(1, self.token)
        self.assertEqual(step["next_action"], "wait")
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        self.assertEqual(batch["next_action"], "wait")
        self.assertEqual([task["role"] for task in batch["tasks"]], ["code"])
        self.assertEqual(self.issue()["code"], self.access["code"])
        code = self.access["code"]
        self.assertEqual(self.request(code, "list"), [])
        key = self.request(code, "add", finding=OBSERVATION)["id"]
        self.assertNotEqual(key, saved["id"])
        for ids in ([], [saved["id"]], [key, key], ["O-2"]):
            with self.assertRaisesRegex(ValueError, "journal ID"):
                self.record("code", *ids)
        self.record("code", key)
        self.assertEqual(self.review.show(1, self.token)["next_action"], "triage")

    def test_interrupted_batch_recovers_one_note_after_all_threads(self):
        for index, role in enumerate(("code", "tests"), 1):
            self.request(self.access[role], "add", finding=dict(OBSERVATION, cause=role))
            self.confirm(f"O-{index}", dict(finding=dict(priority="high", body=f"Check {role}.")))
            receipt = publication.publish_ready(self.review, 1, self.token)
            self.assertTrue(receipt["note_due"])
            self.assertNotIn("status_note", receipt)
        self.assertEqual([d["status"] for d in self.item["discussions"]], ["open", "open"])
        self.review.release(1, self.token)
        self.assertTrue(self.start()["publication_due"])
        report = publication.publish_ready(self.review, 1, self.token)
        first, second, note = self.item["discussions"]
        self.assertEqual(report["status_note"], note["notes"][0]["id"])
        for thread in (first, second):
            self.assertIn(f"(mr/1#note_{thread['notes'][0]['id']})", note["notes"][0]["body"])
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        self.assertFalse(self.review.show(1, self.token)["publication_due"])

    def second_report_due(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.publish_batch()
        old = self.item["discussions"][-1]
        self.request(self.access["tests"], "add", finding=dict(OBSERVATION, cause="missing test"))
        self.confirm("O-2", dict(finding=dict(priority="low", body="Missing test.")))
        self.assertTrue(publication.publish_ready(self.review, 1, self.token)["note_due"])
        return old

    def test_relocation_recovers_the_replacement_after_a_lost_response(self):
        old = self.second_report_due()
        post = self.api.post_note

        def lose(*args):
            post(*args)
            raise TimeoutError

        with patch.object(self.api, "post_note", side_effect=lose), self.assertRaises(TimeoutError):
            publication.publish_ready(self.review, 1, self.token)
        discussions = self.item["discussions"]
        self.assertIn(old, discussions)
        replacement = discussions[-1]["notes"][0]
        self.review.release(1, self.token)
        self.assertTrue(self.start()["publication_due"])
        with patch.object(self.api, "post_note", side_effect=AssertionError):
            result = publication.publish_ready(self.review, 1, self.token)
            self.assertEqual(result["status_note"], replacement["id"])
            self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        self.assertEqual([d["status"] for d in discussions], ["open", "open", "comment"])
        self.assertNotIn(old, discussions)

    def test_relocation_keeps_the_old_note_until_readback(self):
        old = self.second_report_due()
        with (patch.object(self.api, "post_note", side_effect=lambda i, b: note(300, 1, body=b)),
              self.assertRaisesRegex(ValueError, "replacement report not visible")):
            publication.publish_ready(self.review, 1, self.token)
        self.assertIn(old, self.item["discussions"])
        self.assertTrue(self.review.show(1, self.token)["publication_due"])

    def test_relocation_preserves_a_reply_that_arrives_during_the_post(self):
        old = self.second_report_due()
        post = self.api.post_note

        def reply(*args):
            old["status"] = "open"
            old["notes"].append(note(500, 2, body="What changed?"))
            return post(*args)

        with patch.object(self.api, "post_note", side_effect=reply):
            result = publication.publish_ready(self.review, 1, self.token)
        self.assertIn(old, self.item["discussions"])
        root, response = old["notes"]
        self.assertIn("⚪ Устарело", root["body"])
        self.assertNotIn("<!-- ori-mr-review:", root["body"])
        self.assertEqual(response, note(500, 2, body="What changed?"))
        self.assertEqual(self.item["discussions"][-1]["notes"][0]["id"], result["status_note"])

    def test_failed_cleanup_retries_only_publication_before_omitting_the_report(self):
        receipt = self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.publish_batch()
        self.record("code", receipt["id"])
        self.record("tests")
        with patch.object(self.api, "delete_note", side_effect=TimeoutError), self.assertRaises(
            TimeoutError
        ):
            self.complete()
        self.review.release(1, self.token)
        self.assertEqual(self.review.show(1)["reason"], "completion_pending")
        self.assertEqual(self.start()["action"], "follow_up")
        with patch.object(self.api, "post_note", side_effect=AssertionError):
            self.assertIsNone(self.complete()["completion_note_id"])
        self.assertFalse(self.review.show(1)["review_needed"])
        self.assertEqual([d["status"] for d in self.item["discussions"]], ["open"])

    def test_lost_note_response_updates_only_the_existing_status(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        publication.publish_ready(self.review, 1, self.token)
        post = self.api.post_note

        def lose(*args):
            post(*args)
            raise TimeoutError

        with patch.object(self.api, "post_note", side_effect=lose):
            with self.assertRaises(TimeoutError):
                publication.publish_ready(self.review, 1, self.token)
        self.review.release(1, self.token)
        self.assertTrue(self.start()["publication_due"])
        result = publication.publish_ready(self.review, 1, self.token)
        self.assertIn("status_note", result)
        self.assertEqual(len(self.item["discussions"]), 2)

    def test_github_recovers_the_thread_before_posting_the_partial_status(self):
        api = Fixture()
        review = Review(api, self.db, MESSAGES)
        token = review.start(1)["token"]
        review.review_passes(1, token, scope="standard")
        submit(review, 1, token, role="code", agent="agent", findings=[OBSERVATION],
               models=["model-code"], coverage=dict(reviewed=["a.c"]))
        assess(review, token)
        snap = review.show(1, token)
        with patch("ori.mr.review.anchors.unique_line", return_value=1):
            publication.confirm(review, 1, token, snap["discussion_at"], "O-1",
                                "Verified", INLINE)
            with patch("ori.mr.review.anchors.unique_line", return_value=None):
                with self.assertRaisesRegex(ValueError, "placement changed"):
                    publication.publish_ready(review, 1, token)
            self.assertFalse(api.writes)
            self.assertEqual(api.comments, [])
            self.assertEqual(api.issues, [])
            self.assertFalse(review.show(1, token)["pending_publications"])
            api.lose_response = True
            with self.assertRaises(TimeoutError):
                publication.publish_ready(review, 1, token)
        api.lose_response = False
        review.release(1, token)
        token = review.start(1)["token"]
        publication.publish_ready(review, 1, token)
        self.assertEqual(len(api.issues), 0)
        publication.publish_ready(review, 1, token)
        self.assertEqual(len(api.comments), 1)
        self.assertEqual(len(api.issues), 1)
        self.assertIn("| Review | 🟡 In progress |", api.issues[0]["body"])
        entries = review.journal(1)["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries["O-1"]["models"], ["model-code"])
        for row in (api.comments[0], api.issues[0]):
            self.assertIn("— LLM Codex · `model-code`", row["body"])
        review.release(1, token)
        api.pr["head"]["sha"] = "next"
        api.parents = ["tip", "next"]
        claim = review.start(1)
        self.assertTrue(claim["publication_due"])
        publication.publish_ready(review, 1, claim["token"])
        self.assertEqual(api.issues, [])
        self.assertEqual(api.writes[-1][0], "issues/comments/20")

    def record(self, role, *ids):
        submit(self.review, 1, self.token, role=role, agent=role, ids=list(ids),
               coverage=dict(reviewed=[] if role == "tests" else ["a.c"]))

    def complete(self, *, notify_unverified=False):
        snap = self.review.show(1, self.token)
        return self.review.complete(1, snap["version"]["id"], self.token, snap["threads_at"],
                                    notify_unverified=notify_unverified)

    def repeat(self, with_threads=True, extras=(), scope="standard"):
        ids = []
        if with_threads:
            ids.append(self.request(self.access["code"], "add", finding=OBSERVATION)["id"])
        self.record("code", *ids)
        self.record("tests")
        if with_threads:
            self.confirm()
            publication.publish_ready(self.review, 1, self.token)
        self.complete()
        self.item["version"] = version(21, head="second")
        self.start()
        self.review.review_passes(1, self.token, scope=scope, extras=extras)
        return self.issue()

    def test_incremental_code_retry_cannot_read_parallel_thread_observations(self):
        access = self.repeat(extras=["threads=other", "code=other"])
        self.request(access["threads2"], "add", finding=dict(OBSERVATION, cause="private"))
        for slot in ("threads2", "code2"):
            self.review.interrupt(1, self.token, access[slot].stem)
        self.review.release(1, self.token)
        self.start()
        rows = self.request(self.issue()["code2"], "list")
        self.assertNotIn("private", [row.get("cause") for row in rows])

    def test_code_retry_sees_only_prior_history_of_a_carried_duplicate(self):
        access = self.repeat(with_threads=False)
        self.request(access["code"], "add", finding=OBSERVATION)
        assess(self.review, self.token)
        self.review.release(1, self.token)
        self.item["version"] = version(22, head="third")
        self.assertEqual(self.start()["action"], "incremental_review")
        self.review.review_passes(1, self.token, scope="standard")
        access = self.issue()
        finding = dict(OBSERVATION, evidence=["new trace from tests"])
        key = self.request(access["tests"], "add", finding=finding)["id"]
        self.record("tests", key)
        self.review.interrupt(1, self.token, access["code"].stem)
        assess(self.review, self.token, {"O-1": dict(
            verdict="duplicate", duplicate_of="O-2", reason="matches the new trace",
        )})
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code"])
        retry = self.issue()["code"]
        prior, current = self.review.journal(1)["entries"]["O-1"]["history"]
        self.assertEqual(current["assessment"]["duplicate_of"], "O-2")
        self.assertEqual(current["decision"]["candidate"], "O-2")
        self.assertEqual(self.request(retry, "show", "O-1")["history"], [prior])
        self.assertEqual(self.request(retry, "search", "new trace"), [])
        with self.assertRaisesRegex(ValueError, "unknown entry"):
            self.request(retry, "show", "O-2")

    def test_missing_replica_is_partial_even_with_full_peer_coverage(self):
        self.repeat(with_threads=False, extras=["code=other"])
        self.record_files()
        self.exhaust("code2")
        result = self.complete()
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["file_coverage"]["reviewed"], 1)
        self.verify_new_revision(6)

    def test_disagreeing_threads_reviewers_need_an_independent_recheck(self):
        access = self.repeat(extras=["threads=other"])
        self.assertEqual(set(access), {"threads", "threads2", "code", "tests"})
        self.record_files()
        snap = self.review.show(1, self.token)
        thread = snap["discussions"][0]
        tid = thread["id"]
        fixed = dict(status="fixed", evidence="guard restored", remaining=None,
                     seen_at=thread["seen_at"])
        first = submit(self.review, 1, self.token, role="threads", agent="t1", ids=[],
                       thread_verdicts={tid: fixed})
        self.assertEqual(first["pending_roles"], ["threads2"])
        self.assertFalse(self.review.show(1, self.token)["pending_resolutions"])
        partial = dict(fixed, status="partial", remaining="reads still affected")
        step = submit(self.review, 1, self.token, role="threads2", agent="t2", ids=[],
                      thread_verdicts={tid: partial})
        self.assertEqual(step["recheck_threads"], [tid])
        with self.assertRaisesRegex(ValueError, "recheck"):
            self.complete()
        self.review.update_thread(1, self.token, tid, seen_at=thread["seen_at"], verdict=partial)
        self.assertEqual(self.complete()["completeness"], "complete")

    def record_files(self):
        self.record("code")
        self.record("tests")

    def test_successful_pushes_spend_no_budget_and_again_cannot_replenish_it(self):
        for number in range(21, 29):
            self.record_files()
            self.assertEqual(self.complete()["outcome"], "clean")
            self.item["version"] = version(number, head=f"push-{number}")
            self.start()
            step = self.review.review_passes(1, self.token, scope="standard")
            self.assertEqual(step["file_interruptions"], 0)
            self.issue()
        self.record("tests")
        self.exhaust("code")
        self.complete()
        self.token = self.review.start(1, 28, again=True)["token"]
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["file_interruptions"], 6)
        self.assertEqual(step["ready_roles"], [])
        self.assertEqual(self.complete()["outcome"], "partial")
        self.item["version"] = version(29, head="fresh")
        queued = self.review.retry(1)
        self.assertEqual(queued["next_action"], "plan_passes")
        self.assertEqual(self.start()["file_interruptions"], 0)
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["ready_roles"], ["code", "tests"])

    def test_rebase_preserves_pending_work_and_reset_does_not_repeat_success(self):
        self.record("tests")
        self.review.interrupt(1, self.token, self.files["code"].stem)
        self.review.release(1, self.token)
        self.item["version"] = version(21, base="advanced", head="rebased")
        with patch("ori.mr.review.revision.equivalent", return_value=True):
            resumed = self.start()
        self.assertEqual(resumed["completed_roles"], ["tests"])
        self.assertEqual(resumed["ready_roles"], ["code"])
        self.assertEqual(resumed["file_interruptions"], 1)
        self.assertEqual(resumed["review_plan"]["version"]["head"], "rebased")
        self.assertEqual(set(self.issue()), {"code"})
        self.record("code")
        self.assertEqual(self.complete()["outcome"], "clean")
        self.assertFalse(self.review.retry(1)["queued"])
        self.assertEqual(self.review.state.checkpoint(1)["budget"]["files"], 0)
        self.assertFalse(self.review.start(1)["claimed"])

    def test_file_limit_leaves_threads_active_after_push_and_reset_keeps_history(self):
        self.repeat()
        self.record("tests")
        self.record_threads()
        for attempt in range(6):
            self.review.interrupt(1, self.token, self.files["code"].stem)
            if attempt < 5:
                self.review.release(1, self.token)
                self.assertEqual(self.start()["ready_roles"], ["code", "threads"])
                self.issue()
                self.record_threads()
        self.assertEqual(self.complete()["outcome"], "partial")
        self.item["version"] = version(22, head="updated")
        self.start()
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["waived_roles"], ["code", "tests"])
        self.assertEqual(step["ready_roles"], ["threads"])
        self.issue()
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertEqual(set(self.review.retry(1)["roles"]), {"code", "tests", "threads"})
        plan = self.start()["review_plan"]
        self.assertEqual(plan["budget"]["files"], 0)
        self.assertEqual(len(plan["budget"]["resets"]), 1)

    def test_notice_requires_all_owned_open_budgets_and_complete_inventory(self):
        item = dict(missing_agent_threads=[], discussions=[
            dict(id="gap", status="open", agent_created=True),
            dict(id="verified", status="open", agent_created=True),
            dict(id="closed", status="resolved", agent_created=True),
            dict(id="human", status="open", agent_created=False),
        ])
        gaps = {"gap", "closed", "human"}
        budget = dict(files=6, threads={"gap": 3, "verified": 3})
        self.assertEqual(plan.terminal_threads(item, budget, gaps), {"gap"})
        self.assertFalse(plan.terminal_threads(dict(item, threads_syncing=True), budget, gaps))
        self.assertFalse(plan.terminal_threads(item, dict(budget, files=5), gaps))
        self.assertFalse(plan.terminal_threads(item, budget, set()))
        item["missing_agent_threads"] = ["missing"]
        self.assertFalse(plan.terminal_threads(item, budget, gaps))
        item["missing_agent_threads"] = []
        budget["threads"]["verified"] = 2
        self.assertFalse(plan.terminal_threads(item, budget, gaps))
        del budget["threads"]["verified"]
        self.assertFalse(plan.terminal_threads(item, budget, gaps))

    def test_verified_peer_delays_notices_until_closure(self):
        self.repeat()
        self.record("tests")
        self.exhaust("code", "threads", limit=5)
        self.review.release(1, self.token)
        old = self.item["discussions"][0]
        peer = dict(id="peer", status="open", notes=[note(600, 1)])
        self.item["discussions"].append(peer)
        register_thread(self.review, 1, "peer", 600)
        self.start()
        grants = self.issue()
        self.save_thread(grants["threads"], "peer")
        self.review.interrupt(1, self.token, grants["code"].stem)
        self.review.interrupt(1, self.token, grants["threads"].stem)
        first = self.complete(notify_unverified=True)
        self.assertEqual(first["verification_notices"], {})
        budget = self.review.state.checkpoint(1)["budget"]
        self.assertEqual(budget["files"], 6)
        self.assertEqual(budget["threads"], {old["id"]: 3})
        self.assertEqual(len(old["notes"]), 1)
        self.assertEqual(queue_view(self.review)["thread_checks"]["state"], "partial")

        peer["status"] = "resolved"
        self.assertEqual(self.start()["next_action"], "reconcile")
        with patch("ori.agents.codex.runs.reviewer_model", return_value=None):
            done = self.complete(notify_unverified=True)
        self.assertEqual(done["verification_notices"], {old["id"]: old["notes"][-1]["id"]})
        self.assertEqual(queue_view(self.review)["thread_checks"]["state"], "failed")
        self.assertEqual(len(peer["notes"]), 1)
        self.assertEqual(len(old["notes"]), 2)
        self.assertIn("\n\n— LLM Codex\n\n<!--", old["notes"][-1]["body"])
        self.assertFalse(self.review.start(1)["claimed"])

    def test_exhaustion_alone_does_not_authorize_replies(self):
        self.repeat()
        self.record("tests")
        self.exhaust("code", "threads")
        self.assertEqual(queue_view(self.review)["thread_checks"]["state"], "partial")
        self.assertEqual(self.complete()["verification_notices"], {})
        self.assertEqual(queue_view(self.review)["thread_checks"]["state"], "failed")
        self.assertEqual(len(self.item["discussions"][0]["notes"]), 1)

    def test_terminal_notice_is_idempotent_and_invisible_to_review_and_autofix(self):
        from ori.mr.observations import compact

        self.repeat()
        self.record("tests")
        thread = self.item["discussions"][0]
        self.exhaust("code", "threads")
        before = compact(self.api.discussion_snapshot(1))["discussions"][0]
        snap = self.review.show(1, self.token)
        send = self.api.reply

        def lost(*args):
            send(*args)
            raise TimeoutError

        with (patch.object(self.api, "reply", side_effect=lost),
              patch("ori.agents.codex.runs.reviewer_model", return_value="coordinator-v2"),
              self.assertRaises(TimeoutError)):
            self.review.complete(1, 21, self.token, snap["threads_at"], notify_unverified=True)
        self.assertEqual(thread["status"], "open")
        self.assertEqual(thread["notes"][-1]["body"].split("\n\n<!--")[0], (
            "Не удалось автоматически проверить это замечание. Оставляю обсуждение открытым."
            "\n\n— LLM Codex · `coordinator-v2`"
        ))
        after = compact(self.api.discussion_snapshot(1))["discussions"][0]
        self.assertEqual(before, after)
        self.review.release(1, self.token)
        snap = self.start()
        self.assertEqual(snap["next_action"], "reconcile")
        result = self.review.complete(1, 21, self.token, snap["threads_at"], notify_unverified=True)
        self.assertEqual(result["verification_notices"], {})
        self.assertEqual(len(thread["notes"]), 2)
        self.assertFalse(self.review.start(1)["claimed"])
        thread["notes"].append(note(700, 2, body="Please reconsider"))
        self.assertEqual(self.start()["ready_roles"], [])
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertEqual(len(thread["notes"]), 3)

    def test_verified_peer_is_rechecked_when_another_discussion_triggers_a_round(self):
        self.repeat()
        self.record_files()
        self.record_threads()
        self.complete()
        first = self.item["discussions"][0]["id"]
        self.item["discussions"].append(dict(id="new", status="open", notes=[note(600, 1)]))
        register_thread(self.review, 1, "new", 600)
        self.assertEqual(self.start()["review_plan"]["passes"]["thread_ids"], ["new", first])
        grant = self.issue()["threads"]
        self.save_thread(grant, "new", "partial")
        self.review.interrupt(1, self.token, grant.stem)
        snap = self.review.show(1, self.token)
        self.assertEqual(snap["reviewed_threads"], {"new": "partial"})
        self.assertEqual(snap["review_plan"]["budget"]["threads"], {first: 1})

    def test_third_code_attempt_can_finish_with_the_first_test_report(self):
        self.record("tests")
        for count in (1, 2):
            step = self.review.interrupt(1, self.token, self.files["code"].stem)
            self.assertEqual(step["pending_roles"], ["code"])
            self.assertEqual(step["interruptions"], {"code": count})
            self.assertEqual(step["file_interruptions"], count)
            self.assertFalse(step["waived_roles"])
            self.review.release(1, self.token)
            self.assertEqual(self.start()["ready_roles"], ["code"])
            self.issue()
        self.record("code")
        self.assertEqual(self.complete()["completeness"], "complete")

    def exhaust(self, *roles, limit=6, between="stop", prior=0):
        for attempt in range(1, limit + 1):
            for role in roles:
                for _ in range(2):
                    step = self.review.interrupt(1, self.token, self.files[role].stem)
                    self.assertEqual(step["interruptions"][role], prior + attempt)
            if attempt < limit:
                self.assertEqual(step["next_action"], between)
                self.review.release(1, self.token)
                self.assertCountEqual(self.start()["ready_roles"], roles)
                self.issue()
        return step

    def test_all_file_slots_exhaust_together(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="kernel")
        self.issue()
        first = ["code", "tests", "kernel"]
        step = self.exhaust(*first)
        self.assertCountEqual(step["waived_roles"], first)
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(step["ready_roles"], [])
        self.assertEqual(step["file_interruptions"], 6)
        self.assertEqual(step["interruptions"], dict.fromkeys(first, 6))
        self.assertEqual(self.complete()["outcome"], "partial")
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("❌ Code · ❌ Tests · ❌ Kernel", body)
        self.assertNotIn("| Далее |", body)
        self.assertIsNone(queue_view(self.review)["thread_checks"]["state"])

        self.item["discussions"].append(dict(id="new", status="open", notes=[note(600, 1)]))
        register_thread(self.review, 1, "new", 600)
        self.assertEqual(self.start()["ready_roles"], ["threads"])
        self.assertEqual(list(self.issue()), ["threads"])
        view = queue_view(self.review)
        self.assertEqual((view["state"], view["step"], view["file_interruptions"]),
                         ("running", "threads", 6))
        self.assertEqual([r["role"] for r in view["roles"] if r["waived"]], first)
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "partial")
        view = queue_view(self.review)
        self.assertEqual(view["file_interruptions"], 6)
        self.assertEqual(view["thread_checks"]["state"], "complete")

    def test_sixth_round_waits_for_each_outstanding_file_report(self):
        self.repeat(with_threads=False, scope="kernel")
        self.exhaust("code", "tests", "kernel", limit=5)
        self.review.release(1, self.token)
        self.assertEqual(self.start()["file_interruptions"], 5)
        kernel = self.issue()["kernel"]
        broken = kernel.parent / "observations/broken.json"
        broken.write_text("{")
        self.record("tests")
        snap = self.review.show(1, self.token)
        self.assertEqual(snap["file_interruptions"], 5)
        self.assertEqual(snap["waived_roles"], [])
        self.assertEqual(snap["next_action"], "wait")
        step = self.review.interrupt(1, self.token, self.files["kernel"].stem)
        self.assertEqual(step["waived_roles"], ["kernel"])
        self.assertEqual(step["pending_roles"], ["code"])
        self.assertEqual(step["next_action"], "wait")
        with self.assertRaisesRegex(ValueError, "missing reviewer results: code"):
            self.complete()
        self.record("code")
        publish = publication.publish_status

        def check_diagnostic(*args):
            diagnostic, = kernel.parent.parent.glob("*.errors.json")
            self.assertIn("broken.json", diagnostic.read_text())
            return publish(*args)

        with patch.object(publication, "publish_status", side_effect=check_diagnostic) as post:
            self.assertEqual(self.complete()["outcome"], "partial")
        post.assert_called_once()
        self.assertEqual(broken.read_text(), "{")
        saved = self.review.state.checkpoint(1)["passes"]
        self.assertEqual(self.review.state.checkpoint(1)["budget"]["files"], 6)
        self.assertEqual(set(saved["results"]), {"code", "tests"})

    def test_parallel_interruptions_and_dispatcher_release_count_once_per_round(self):
        self.repeat(with_threads=False, scope="kernel")
        self.record("tests")
        for attempt in (1, 2):
            self.review.interrupt(1, self.token, self.files["kernel"].stem)
            self.review.release(1, self.token, ended_roles=["code", "kernel"])
            step = self.start()
            self.assertEqual(step["file_interruptions"], attempt)
            self.assertEqual(step["interruptions"], {"code": attempt, "kernel": attempt})
            self.assertEqual(step["ready_roles"], ["code", "kernel"])
            self.issue()
        self.record("code")
        self.review.interrupt(1, self.token, self.files["kernel"].stem)
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["kernel"])
        self.issue()
        self.record("kernel")
        self.assertEqual(self.complete()["outcome"], "clean")
        self.assertEqual(self.review.state.checkpoint(1)["budget"]["files"], 3)

    def verify_new_revision(self, interruptions):
        self.assertFalse(self.review.start(1)["claimed"])
        self.item["version"] = version(22, head="amended")
        self.start()
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["interruptions"], {})
        self.assertEqual(step["file_interruptions"], interruptions)
        self.assertEqual(step["ready_roles"], [] if interruptions == 6 else ["code", "tests"])
        self.assertEqual(step["assigned_paths"], dict(code=["a.c"], tests=[]))

    def test_exhaustion_survives_release_and_a_new_revision(self):
        self.record("code")
        step = self.exhaust("tests")
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(step["waived_roles"], ["tests"])
        self.review.release(1, self.token)
        self.assertEqual(self.start()["next_action"], "reconcile")
        result = self.complete()
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["file_coverage"]["reviewed"], 1)
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("❌ Tests", body)
        self.assertNotIn("| Далее |", body)
        self.verify_new_revision(6)

    def test_exhausted_code_still_requires_assessment(self):
        access = self.repeat(with_threads=False)
        self.record("tests")
        self.request(access["code"], "add", finding=OBSERVATION)
        step = self.exhaust("code", between="triage")
        self.assertEqual(step["next_action"], "triage")
        with self.assertRaisesRegex(ValueError, "pending candidate decisions"):
            self.complete()
        assess(self.review, self.token, {"O-1": dict(verdict="rejected")})
        self.assertEqual(self.complete()["outcome"], "partial")
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Файлы | ❌ Code · ✅ Tests |", body)
        self.assertNotIn("| Далее |", body)
        self.verify_new_revision(6)

    def test_fixed_threads_do_not_waive_interrupted_code(self):
        code = self.repeat()["code"]
        self.record("tests")
        broken = code.parent / "observations/broken.json"
        broken.write_text("{")
        snap = self.review.show(1, self.token)
        root = self.item["discussions"][0]
        tid = root["id"]
        self.review.interrupt(1, self.token, self.files["code"].stem)
        with self.assertRaisesRegex(ValueError, "missing reviewer results: code, threads"):
            self.complete()
        verdict = dict(status="fixed", evidence="guard restored", remaining=None,
                       seen_at=snap["discussions"][0]["seen_at"])
        step = submit(self.review, 1, self.token, role="threads", agent="t", ids=[],
                                         thread_verdicts={tid: verdict})
        self.assertEqual(step["waived_roles"], [])
        self.assertEqual(step["next_action"], "stop")
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code", "threads"])
        retry = self.issue()["code"]
        submit(self.review, 1, self.token, role="threads", agent="t2", ids=[],
               thread_verdicts={tid: verdict})
        discussion = self.request(retry, "show", "T-" + tid)["discussion"]
        self.assertEqual(discussion["seen_at"], verdict["seen_at"])
        self.assertEqual(discussion["notes"], snap["discussions"][0]["notes"])
        self.assertNotIn("verdict", discussion)
        self.assertNotIn("remaining", discussion)
        receipt = self.request(retry, "show", "O-1")["history"][0]["decision"]
        self.assertEqual(receipt["discussion"], tid)
        self.assertNotIn("latest_verdict", receipt)
        saved = self.review.journal(1)["entries"]["O-1"]["history"][0]["decision"]
        self.assertEqual(saved["latest_verdict"], "fixed")
        self.record("code")
        with self.assertRaisesRegex(ValueError, "resolve fixed threads"):
            self.complete()
        self.review.update_thread(1, self.token, tid)
        result = self.complete()
        self.assertEqual(result["completeness"], "complete")
        self.assertEqual(result["file_coverage"]["reviewed"], 1)
        self.assertEqual(broken.read_text(), "{")
        diagnostic, = code.parent.parent.glob("*.errors.json")
        self.assertIn("broken.json", diagnostic.read_text())
        self.assertFalse(self.review.start(1)["claimed"])
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Повторное ревью | 🟢 Завершено |", body)
        self.assertIn("| Threads | ✅ Все прежние треды ревьюера закрыты |", body)
        self.assertIn("| Файлы | ✅ Code · ✅ Tests |", body)
        self.assertNotIn("a.c", body)

    def test_update_without_threads_still_requires_both_file_reviewers(self):
        self.assertEqual(list(self.repeat(with_threads=False)), ["code", "tests"])
        self.record("tests")
        with self.assertRaisesRegex(ValueError, "unknown review attempt"):
            self.review.interrupt(1, self.token, "invalid")
        self.review.interrupt(1, self.token, self.files["code"].stem)
        with self.assertRaisesRegex(ValueError, "missing reviewer results: code"):
            self.complete()
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code"])

    def test_three_threads_failures_leave_open_threads_and_end_automatic_retries(self):
        self.repeat()
        self.record_files()
        for attempt in range(1, 4):
            for _ in range(2):
                step = self.review.interrupt(1, self.token, self.files["threads"].stem)
                self.assertEqual(step["interruptions"], {"threads": attempt})
                self.assertEqual(step["file_interruptions"], 0)
            if attempt < 3:
                self.assertEqual(step["next_action"], "stop")
                with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
                    self.complete()
                self.review.release(1, self.token)
                self.assertEqual(self.start()["ready_roles"], ["threads"])
                self.issue()
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(step["waived_roles"], ["threads"])
        self.assertEqual(len(self.item["discussions"]), 1)
        result = self.complete(notify_unverified=True)
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(result["verification_notices"], {})
        self.assertEqual(len(self.item["discussions"][0]["notes"]), 1)
        self.assertEqual(self.item["discussions"][0]["status"], "open")
        self.assertFalse(self.review.start(1)["claimed"])
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("⚠️ Проверено 0/1", body)
        self.item["version"] = version(22, head="third")
        self.start()
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["interruptions"], {})
        self.assertCountEqual(step["ready_roles"], ["code", "tests", "threads"])

    def test_joint_interruptions_preserve_pending_observations(self):
        access = self.repeat()
        self.record("tests")
        self.request(access["code"], "add", finding=OBSERVATION)
        step = self.exhaust("code", "threads", limit=3, between="triage")
        self.assertEqual(step["waived_roles"], [])
        self.assertEqual(step["file_interruptions"], 3)
        for n in range(4, 7):
            self.review.release(1, self.token)
            self.assertEqual(self.start()["ready_roles"], ["code", "threads"])
            self.issue()
            self.review.interrupt(1, self.token, self.files["code"].stem)
            step = self.review.interrupt(1, self.token, self.files["threads"].stem)
            self.assertEqual(step["file_interruptions"], n)
        self.assertEqual(step["interruptions"], {"code": 6, "threads": 6})
        self.assertEqual(step["waived_roles"], ["code", "threads"])
        with self.assertRaisesRegex(ValueError, "pending candidate decisions"):
            self.complete()
        self.assertEqual(step["next_action"], "triage")
        assess(self.review, self.token, {"O-2": dict(verdict="rejected")})
        self.assertEqual(self.complete()["completeness"], "partial")

    def test_file_retry_preserves_the_accepted_threads_replica(self):
        self.repeat(extras=["threads=other"])
        self.record("tests")
        self.record_threads()
        step = self.exhaust("code", "threads2", limit=3)
        self.assertEqual(step["waived_roles"], [])
        before = self.review.show(1, self.token)["review_plan"]["passes"]
        self.review.release(1, self.token)
        resumed = self.start()
        self.assertEqual(resumed["ready_roles"], ["code", "threads2"])
        self.assertCountEqual(resumed["completed_roles"], ["tests", "threads"])
        self.assertEqual(resumed["waived_roles"], [])
        after = resumed["review_plan"]["passes"]
        self.assertEqual(after["thread_ids"], before["thread_ids"])
        for field in ("results", "issued_at", "recorded_at"):
            self.assertEqual(after[field]["threads"], before[field]["threads"])
        self.assertIsNone(resumed["discussions"][0]["verdict"])
        self.issue()
        self.record("code")
        submit(self.review, 1, self.token, role="threads2", agent="peer", ids=[],
               thread_verdicts=before["results"]["threads"]["thread_verdicts"])
        self.assertEqual(self.complete()["outcome"], "findings")
        self.assertFalse(queue_view(self.review)["thread_checks"]["exhausted"])

    def test_reply_between_start_and_issue_inherits_interruptions(self):
        self.repeat()
        self.record("tests")
        self.exhaust("code", "threads", limit=2)
        self.review.release(1, self.token)
        self.start()
        thread = self.item["discussions"][0]
        tid = thread["id"]
        thread["notes"].append(note(300, 2, body="Check again"))
        access = self.issue()
        issued = self.request(access["threads"], "show", "T-" + tid)["discussion"]
        self.assertEqual(issued["notes"][-1]["body"], "Check again")
        first = self.review.interrupt(1, self.token, access["threads"].stem)
        self.assertNotIn("threads", first["waived_roles"])
        saved = self.review.show(1, self.token)["review_plan"]
        self.assertEqual(saved["passes"]["thread_seen"][tid], issued["seen_at"])
        self.assertEqual(saved["budget"]["threads"], {tid: 3})
        self.record("code")
        self.assertEqual(self.complete()["outcome"], "partial")

    def test_unreported_peers_share_the_limit_even_with_fewer_interruptions(self):
        for n in range(1, 7):
            self.review.interrupt(1, self.token, self.files["code"].stem)
            if n == 2:
                self.review.interrupt(1, self.token, self.files["tests"].stem)
            self.review.release(1, self.token)
            step = self.start()
            self.assertEqual(step["file_interruptions"], n)
            self.assertEqual(step["interruptions"]["code"], n)
            if n < 6:
                self.assertEqual(step["ready_roles"], ["code", "tests"])
                self.issue()
        self.assertEqual(step["interruptions"]["tests"], 1)
        self.assertEqual(step["waived_roles"], ["code", "tests"])
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(self.complete()["outcome"], "partial")

    def test_resume_after_unstarted_batch_charges_only_terminal_results(self):
        self.review.release(1, self.token)
        start = self.start()
        self.assertEqual(start["interruptions"], {})
        self.assertEqual(start["file_interruptions"], 0)
        self.issue()
        self.record("code")
        self.review.release(1, self.token, ended_roles=["code", "tests"])
        next_batch = self.start()
        self.assertEqual(next_batch["interruptions"], {"tests": 1})
        self.assertEqual(next_batch["file_interruptions"], 1)
        self.assertEqual(next_batch["ready_roles"], ["tests"])

    def save_thread(self, grant, tid, status="unchanged"):
        discussion = self.request(grant, "show", "T-" + tid)["discussion"]
        verdict = dict(status=status, seen_at=discussion["seen_at"], evidence="pinned lag guard",
                       remaining=None if status == "fixed" else "lag")
        self.assertEqual(self.request(grant, "verdict", tid, verdict), dict(thread=tid))
        return verdict

    def record_threads(self):
        snap = self.review.show(1, self.token)
        ids = snap["review_plan"]["passes"]["thread_ids"]
        reports = {d["id"]: dict(status="unchanged", seen_at=d["seen_at"],
                                 remaining="lag", evidence="lag guard missing")
                   for d in snap["discussions"] if d["id"] in ids}
        return submit(self.review, 1, self.token, role="threads", agent="worker",
                                         ids=[], thread_verdicts=reports)

    def test_push_after_partial_publication_restarts_all_file_assignments(self):
        identity = self.request(self.access["code"], "add", finding=OBSERVATION)["id"]
        self.record("code", identity)
        self.confirm()
        self.publish_batch()
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="fix")
        start = self.start()
        self.assertEqual(start["action"], "full_review")
        with patch("ori.mr.review.passes.changed_files", return_value=[
            ("a.c", "a.c"), ("stable.c", "stable.c"),
        ]):
            plan = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(plan["assigned_paths"]["code"], ["a.c", "stable.c"])
        self.assertCountEqual(self.issue(), ["code", "tests", "threads"])
        self.record_threads()
        self.record("tests")
        self.review.interrupt(1, self.token, self.files["code"].stem)
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code", "threads"])

    def test_each_update_compares_with_the_last_completed_revision(self):
        self.repeat()
        for n in (21, 22):
            previous = self.item["version"]
            self.record("tests")
            self.record_threads()
            step = self.review.interrupt(1, self.token, self.files["code"].stem)
            self.assertEqual(step["file_interruptions"], n - 20)
            self.review.release(1, self.token)
            self.start()
            self.issue()
            self.record("code")
            self.record_threads()
            self.assertEqual(self.complete()["outcome"], "findings")
            self.item["version"] = version(n + 1, head=f"new{n}")
            start = self.start()
            self.assertEqual(start["previous_version"], previous)
            self.assertEqual(start["file_interruptions"], n - 20)
            self.review.review_passes(1, self.token, scope="standard")
            self.issue()
        self.record_files()
        self.record_threads()
        self.assertEqual(self.complete()["completeness"], "complete")

    def test_reply_only_follow_up_preserves_file_coverage_and_limits_threads(self):
        self.repeat()
        self.review.release(1, self.token)
        self.item["discussions"].append(dict(id="other", status="open", notes=[note(600, 1)]))
        register_thread(self.review, 1, "other", 600)
        self.start()
        self.issue()
        self.record_files()
        self.record_threads()
        self.complete()
        thread = self.item["discussions"][0]
        thread["notes"].append(note(300, 2, body="Check again"))
        start = self.start()
        self.assertEqual(start["ready_roles"], ["threads"])
        self.assertEqual(start["review_plan"]["passes"]["thread_ids"], [thread["id"], "other"])
        self.issue()
        step = self.exhaust("threads", limit=3)
        self.assertEqual(step["file_interruptions"], 0)
        self.assertEqual(step["next_action"], "reconcile")

        def check_waiver():
            view = queue_view(self.review)
            self.assertTrue(view["thread_checks"]["exhausted"])
            self.assertEqual(view["thread_checks"]["state"], "partial")
            self.assertEqual([r["role"] for r in view["roles"] if r["waived"]], ["threads"])

        check_waiver()
        self.assertEqual(self.complete()["outcome"], "partial")
        check_waiver()
        self.assertFalse(self.review.start(1)["claimed"])
        saved = self.review.state.checkpoint(1)["passes"]
        self.assertIn("code", saved["results"])
        self.assertEqual(queue_view(self.review)["file_interruptions"], 0)
        thread["notes"].append(note(301, 2, body="Does this explain the guard?"))
        self.assertEqual(self.start()["ready_roles"], [])
        self.assertEqual(self.complete()["outcome"], "partial")
        self.review.retry(1)
        self.assertEqual(self.start()["ready_roles"], ["threads"])
        self.issue()
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "findings")

    def test_new_reply_cannot_reset_an_existing_threads_budget(self):
        self.record("code")
        self.record("tests")
        self.complete()
        for i, tid in enumerate(("a", "b"), 400):
            self.item["discussions"].append(dict(id=tid, status="open",
                                                  notes=[note(i, 1), note(i + 10, 2)]))
            register_thread(self.review, 1, tid, i)
        for n in range(3):
            if n == 2:
                self.item["discussions"][-1]["notes"].append(note(500, 2, body="Another reply"))
            self.assertEqual(self.start()["ready_roles"], ["threads"])
            self.issue()
            self.review.interrupt(1, self.token, self.files["threads"].stem)
            self.review.release(1, self.token)
        snap = self.start()
        self.assertEqual(snap["next_action"], "reconcile")
        self.assertEqual(snap["review_plan"]["budget"]["threads"], {"a": 3, "b": 3})
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertFalse(self.review.start(1)["claimed"])
        self.item["discussions"][0]["notes"].append(note(501, 2, body="Retry A"))
        self.assertEqual(self.start()["ready_roles"], [])
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertEqual(queue_view(self.review)["thread_checks"]["exhausted"], ["a", "b"])

    def test_verdict_survives_release_and_only_unfinished_checks_resume(self):
        self.record_files()
        self.complete()
        for i, tid in enumerate(("a", "b"), 400):
            self.item["discussions"].append(dict(id=tid, status="open", notes=[note(i, 1)]))
            register_thread(self.review, 1, tid, i)
        self.start()
        grant = self.issue()["threads"]
        verdict = self.save_thread(grant, "a", "fixed")
        self.cli(grant, "verdict", "a", finding=verdict)
        self.cli(grant, "verdict", "a", finding=dict(verdict, evidence="changed"), expected=2)
        self.cli(grant, "verdict", "b", finding=verdict, expected=2)
        self.cli(grant, "verdict", "other", finding=verdict, expected=2)
        self.review.release(1, self.token, ended_roles=["threads"])
        paused, = self.db.execute(
            "SELECT response FROM attempts WHERE id=?", (grant.stem,)
        ).fetchone()
        self.assertEqual(json.loads(paused)["thread_verdicts"], {"a": verdict})
        resumed = self.start()
        self.assertEqual(resumed["pending_resolutions"], ["a"])
        passes = resumed["review_plan"]["passes"]
        self.assertEqual(resumed["review_plan"]["budget"]["threads"], {"b": 1})
        self.assertEqual(passes["thread_ids"], ["b"])
        self.issue()
        self.record_threads()
        self.review.update_thread(1, self.token, "a")
        self.assertEqual(self.complete()["completeness"], "complete")

    def test_closed_last_gap_stops_after_an_interrupted_partial_report(self):
        self.repeat()
        self.record_files()
        self.review.release(1, self.token)
        thread = dict(id="other", status="open", notes=[note(600, 1)])
        self.item["discussions"].append(thread)
        register_thread(self.review, 1, "other", 600)
        self.start()
        grant = self.issue()["threads"]
        self.save_thread(grant, self.item["discussions"][0]["id"])
        self.review.interrupt(1, self.token, grant.stem)
        self.review.release(1, self.token)
        thread["status"] = "resolved"
        self.assertEqual(self.start()["next_action"], "reconcile")
        self.assertEqual(self.complete()["outcome"], "findings")
        self.assertFalse(self.review.start(1)["claimed"])

    def add_peer(self):
        peer = dict(id="peer", status="open", notes=[note(600, 1)])
        self.item["discussions"].append(peer)
        register_thread(self.review, 1, "peer", 600)
        return peer

    def test_follow_up_only_requests_missing_votes_on_an_unchanged_peer(self):
        self.repeat(extras=["threads=other"])
        self.record_files()
        self.record_threads()
        tid = self.item["discussions"][0]["id"]
        self.exhaust("threads2", limit=3)
        self.assertEqual(self.complete()["outcome"], "partial")
        self.add_peer()
        self.start()
        access = self.issue()
        self.assertEqual(set(access), {"threads", "threads2"})
        saved = self.review.state.current_claim(1)[1]
        self.assertEqual(saved["passes"]["assignments"]["threads2"]["model"], "other")
        self.assertEqual(list(saved["issued"]["threads"]["threads"]), ["peer"])
        self.assertEqual(list(saved["issued"]["threads2"]["threads"]), ["peer", tid])
        for slot in ("threads", "threads2"):
            self.save_thread(access[slot], "peer")
            if slot == "threads2":
                self.save_thread(access[slot], tid, "fixed")
            submit(self.review, 1, self.token, role=slot, agent=slot, ids=[])
        self.assertEqual(self.review.show(1, self.token)["recheck_threads"], [tid])
        with self.assertRaisesRegex(ValueError, "resolution requires"):
            self.review.update_thread(1, self.token, tid)
        with self.assertRaisesRegex(ValueError, "recheck"):
            self.complete()

    def test_follow_up_without_dispatch_preserves_an_untouched_vote(self):
        self.repeat(extras=["threads=other"])
        self.record_files()
        a = self.item["discussions"][0]["id"]
        b = self.add_peer()
        self.review.release(1, self.token)
        self.start()
        self.issue()
        self.record_threads()
        self.exhaust("threads2", limit=3)
        self.complete()
        b["notes"].append(note(601, 2))
        self.assertEqual(self.start()["ready_roles"], [])
        self.complete()
        self.item["discussions"].append(dict(id="new", status="open", notes=[note(602, 1)]))
        register_thread(self.review, 1, "new", 602)
        self.start()
        self.issue()
        issued = self.review.state.current_claim(1)[1]["issued"]
        self.assertCountEqual(issued["threads"]["threads"], ["new", "peer"])
        self.assertCountEqual(issued["threads2"]["threads"], ["new", "peer", a])

    def test_split_survives_restarting_a_follow_up_for_another_discussion(self):
        self.repeat(extras=["threads=other"])
        self.record_files()
        self.record_threads()
        a = self.item["discussions"][0]["id"]
        self.exhaust("threads2", limit=3)
        self.complete()
        self.add_peer()
        self.start()
        access = self.issue()
        self.save_thread(access["threads2"], "peer")
        self.save_thread(access["threads2"], a, "fixed")
        submit(self.review, 1, self.token, role="threads2", agent="t2", ids=[])
        self.review.release(1, self.token, ended_roles=["threads"])
        resumed = self.start()
        self.assertEqual(resumed["recheck_threads"], [a])
        self.assertNotIn(a, resumed["review_plan"]["passes"].get("rechecked", {}))
        self.assertEqual(list(self.issue()), ["threads"])
        self.save_thread(self.files["threads"], "peer")
        submit(self.review, 1, self.token, role="threads", agent="t", ids=[])
        with self.assertRaisesRegex(ValueError, "resolution requires"):
            self.review.update_thread(1, self.token, a)
        with self.assertRaisesRegex(ValueError, "recheck"):
            self.complete()

    def test_manual_retry_cancelled_before_dispatch_keeps_verified_peers(self):
        self.repeat()
        self.record_files()
        a = self.item["discussions"][0]["id"]
        b = self.add_peer()
        self.review.release(1, self.token)
        self.start()
        grant = self.issue()["threads"]
        self.save_thread(grant, a)
        self.save_thread(grant, "peer", "unverified")
        submit(self.review, 1, self.token, role="threads", agent="t", ids=[])
        self.assertEqual(self.complete()["outcome"], "partial")
        self.review.retry(1)
        self.start()
        b["status"] = "resolved"
        self.assertEqual(self.issue(), {})
        self.assertEqual(self.complete()["completeness"], "complete")
        self.assertEqual(queue_view(self.review)["thread_checks"]["verified"], 1)

    def test_unverified_arbitration_can_be_retried(self):
        self.repeat(extras=["threads=other"])
        self.record_files()
        tid = self.item["discussions"][0]["id"]
        for slot, status in (("threads", "fixed"), ("threads2", "unchanged")):
            vote = self.save_thread(self.files[slot], tid, status)
            submit(self.review, 1, self.token, role=slot, agent=slot, ids=[])
        self.review.update_thread(1, self.token, tid, seen_at=vote["seen_at"],
                                  verdict=dict(vote, status="unverified"))
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertEqual(self.review.retry(1)["roles"], ["threads", "threads2"])
        self.start()
        self.assertEqual(set(self.issue()), {"threads", "threads2"})

    def test_cancelled_follow_up_keeps_verified_peers(self):
        self.repeat()
        self.record_files()
        self.record_threads()
        self.complete()
        peer = self.add_peer()
        self.start()
        peer["status"] = "resolved"
        self.assertEqual(self.issue(), {})
        self.assertEqual(self.complete()["completeness"], "complete")
        self.assertEqual(queue_view(self.review)["thread_checks"]["verified"], 1)

    def test_retry_after_closure_only_resets_counters(self):
        self.repeat()
        self.record_files()
        self.exhaust("threads", limit=3)
        self.complete()
        self.item["discussions"][0]["status"] = "resolved"
        self.start()
        self.complete()
        self.assertFalse(self.review.retry(1)["queued"])
        self.assertEqual(self.review.state.checkpoint(1)["budget"]["threads"], {})
        self.assertFalse(self.review.start(1)["claimed"])

    def test_reopened_discussion_between_retry_and_claim_is_dispatched(self):
        self.repeat()
        self.record_files()
        self.record_threads()
        self.complete()
        first = self.item["discussions"][0]
        first["status"] = "resolved"
        self.add_peer()
        self.start()
        self.save_thread(self.issue()["threads"], "peer", "unverified")
        submit(self.review, 1, self.token, role="threads", agent="t", ids=[])
        self.complete()
        self.review.retry(1)
        first["status"] = "open"
        self.start()
        self.issue()
        saved = self.review.state.current_claim(1)[1]
        self.assertCountEqual(saved["issued"]["threads"]["threads"], ["peer", first["id"]])

    def test_settled_partial_verdict_is_visible_on_resume(self):
        self.repeat()
        self.record_files()
        self.review.release(1, self.token)
        self.add_peer()
        self.start()
        self.save_thread(self.issue()["threads"], "peer", "partial")
        self.review.release(1, self.token, ended_roles=["threads"])
        resumed = self.start()
        self.assertEqual(resumed["reviewed_threads"], {"peer": "partial"})
        self.item["discussions"][-1]["notes"].append(note(601, 2))
        self.assertEqual(self.review.show(1, self.token)["reviewed_threads"], {})

    def test_new_reply_brings_exhausted_discussion_unless_trigger_closes(self):
        self.repeat()
        self.record_files()
        self.exhaust("threads", limit=3)
        self.complete()
        old = self.item["discussions"][0]["id"]
        thread = dict(id="new", status="open", notes=[note(600, 1), note(601, 2)])
        self.item["discussions"].append(thread)
        register_thread(self.review, 1, "new", 600)
        snap = self.start()
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], ["new", old])
        thread["status"] = "resolved"
        self.assertEqual(self.issue(), {})
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertFalse(self.review.start(1)["claimed"])
        thread["status"] = "open"
        self.assertEqual(self.start()["review_plan"]["passes"]["thread_ids"], ["new", old])
        self.issue()
        self.record_threads()
        self.assertEqual(self.complete()["completeness"], "complete")

    def test_unverified_verdict_joins_file_retry_without_starting_one(self):
        self.repeat()
        self.record("tests")
        tid = self.item["discussions"][0]["id"]
        self.save_thread(self.files["threads"], tid, "unverified")
        submit(self.review, 1, self.token, role="threads", agent="t", ids=[])
        self.review.interrupt(1, self.token, self.files["code"].stem)
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code", "threads"])
        self.issue()
        self.record("code")
        self.save_thread(self.files["threads"], tid, "unverified")
        self.review.interrupt(1, self.token, self.files["threads"].stem)
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertFalse(self.review.start(1)["claimed"])
        self.assertEqual(self.review.retry(1)["roles"], ["threads"])
        self.start()
        self.issue()
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "findings")

    def test_disagreement_on_manual_retry_requires_a_fresh_verdict(self):
        self.repeat(extras=["threads=other"])
        self.record_files()
        tid = self.item["discussions"][0]["id"]
        for slot in ("threads", "threads2"):
            self.save_thread(self.files[slot], tid, "unverified")
            submit(self.review, 1, self.token, role=slot, agent=slot, ids=[])
        self.assertEqual(self.complete()["outcome"], "partial")
        self.review.retry(1)
        self.start()
        self.issue()
        for slot, status in (("threads", "fixed"), ("threads2", "unchanged")):
            verdict = self.save_thread(self.files[slot], tid, status)
            submit(self.review, 1, self.token, role=slot, agent=slot, ids=[])
        self.assertEqual(self.review.show(1, self.token)["recheck_threads"], [tid])
        with self.assertRaisesRegex(ValueError, "recheck"):
            self.complete()
        self.review.update_thread(1, self.token, tid, seen_at=verdict["seen_at"], verdict=verdict)
        self.assertEqual(self.complete()["outcome"], "findings")

    def test_manual_retry_keeps_incremental_range_and_finished_roles(self):
        self.repeat()
        self.record("tests")
        self.exhaust("code", "threads")
        self.assertEqual(self.complete()["outcome"], "partial")
        before = self.review.state.checkpoint(1)["passes"]
        self.assertEqual(self.review.retry(1)["roles"], ["code", "threads"])
        self.assertEqual(queue_view(self.review)["state"], "pending")
        with self.assertRaisesRegex(ValueError, "pending"):
            self.review.retry(1)
        resumed = self.start()
        self.assertEqual(resumed["previous_version"], version(20))
        self.assertEqual(resumed["completed_roles"], ["tests"])
        self.assertEqual(resumed["file_interruptions"], 0)
        passes = resumed["review_plan"]["passes"]
        self.assertEqual(resumed["review_plan"]["budget"]["threads"], {})
        self.assertEqual(passes["attempts"], before["attempts"])
        self.assertEqual(set(self.issue()), {"code", "threads"})
        self.record("code")
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "findings")
        with self.assertRaisesRegex(ValueError, "partial"):
            self.review.retry(1)

    def test_closed_thread_leaves_no_retry_and_a_new_one_has_three_attempts(self):
        self.repeat()
        self.record_files()
        self.exhaust("threads", limit=2)
        self.review.release(1, self.token)
        self.item["discussions"][0]["status"] = "resolved"
        resumed = self.start()
        self.assertEqual(resumed["next_action"], "reconcile")
        self.assertFalse(resumed["review_plan"]["passes"]["thread_ids"])
        self.assertFalse(queue_view(self.review)["thread_checks"]["exhausted"])
        self.review.release(1, self.token)
        self.item["discussions"].append(dict(id="new", status="open", notes=[note(600, 1)]))
        register_thread(self.review, 1, "new", 600)
        resumed = self.start()
        self.assertEqual(resumed["review_plan"]["passes"]["thread_ids"], ["new"])
        self.assertEqual(resumed["ready_roles"], ["threads"])
        self.issue()
        self.assertEqual(self.exhaust("threads", limit=3, prior=2)["next_action"], "reconcile")
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertEqual(queue_view(self.review)["thread_checks"]["exhausted"], ["new"])

    def test_last_thread_closes_between_start_and_issue(self):
        self.repeat()
        self.record_files()
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["threads"])
        self.item["discussions"][0]["status"] = "resolved"
        result = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        self.assertEqual(result["next_action"], "reconcile")
        self.assertEqual(result["tasks"], [])
        self.assertEqual(self.complete()["outcome"], "clean")

    def test_coordinator_recheck_keeps_limits_private(self):
        access = self.repeat()
        key = self.request(access["tests"], "add", finding=OBSERVATION)["id"]
        self.record("tests", key)
        self.confirm("O-2", dict(finding=dict(priority="low", body="A new failure.")))
        self.assertTrue(publication.publish_ready(self.review, 1, self.token)["note_due"])
        self.exhaust("code", "threads", limit=3)
        old = self.item["discussions"][0]
        old["notes"].append(note(601, 2, body="Please reconsider"))
        snap = self.review.show(1, self.token)
        self.assertEqual(snap["recheck_threads"], [old["id"]])
        self.review.update_thread(1, self.token, old["id"],
                                  seen_at=snap["discussions"][0]["seen_at"], verdict=dict(
                                      status="unverified", evidence="No trace", remaining="Lag"))
        self.assertTrue(queue_view(self.review)["thread_checks"]["exhausted"])
        result = publication.publish_ready(self.review, 1, self.token)
        self.assertIn("status_note", result)
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Threads |", body)
        self.assertIn("Code", body)
        self.assertNotIn("3/3", body)

    def test_reply_on_the_last_attempt_requires_a_recheck_before_release(self):
        self.repeat()
        self.record_files()
        self.exhaust("threads", limit=3)
        thread = self.item["discussions"][0]
        thread["notes"].append(note(601, 2, body="Please reconsider"))
        snap = self.review.show(1, self.token)
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], [thread["id"]])
        self.assertEqual(snap["recheck_threads"], [thread["id"]])
        with self.assertRaisesRegex(ValueError, "recheck: " + thread["id"]):
            self.review.complete(1, 21, self.token, snap["threads_at"])
        self.recheck_reply(snap)

    def recheck_reply(self, snap):
        tid, = snap["recheck_threads"]
        thread = next(d for d in snap["discussions"] if d["id"] == tid)
        self.review.update_thread(1, self.token, tid, seen_at=thread["seen_at"], verdict=dict(
            status="unverified", evidence="Reply lacks a trace", remaining="Need a trace",
        ))
        self.assertEqual(queue_view(self.review)["thread_checks"]["exhausted"], [tid])
        self.assertEqual(self.complete()["outcome"], "partial")
        saved = self.review.state.checkpoint(1)["passes"]
        self.assertEqual(saved["thread_seen"][tid], thread["seen_at"])
        self.assertEqual(self.review.state.checkpoint(1)["budget"]["threads"][tid], 3)
        self.assertTrue(queue_view(self.review)["thread_checks"]["exhausted"])
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertNotIn("3/3", body)
        self.assertNotIn("| Далее |", body)

    def test_closed_and_exhausted_threads_cannot_reactivate_each_other(self):
        self.late_reply_after_closure()
        self.review.release(1, self.token)
        resumed = self.start()
        self.assertEqual(resumed["review_plan"]["passes"]["thread_ids"],
                         [self.item["discussions"][0]["id"]])
        self.assertEqual(resumed["ready_roles"], [])
        self.assertTrue(queue_view(self.review)["thread_checks"]["exhausted"])

    def test_recheck_after_closure_preserves_both_budgets(self):
        self.late_reply_after_closure()
        self.recheck_reply(self.review.show(1, self.token))
        self.assertEqual(self.review.state.checkpoint(1)["budget"]["threads"]["new"], 1)

    def late_reply_after_closure(self):
        self.repeat(extras=["threads=other"])
        self.record_files()
        old = self.item["discussions"][0]
        self.exhaust("threads", "threads2", limit=2)
        self.review.release(1, self.token)
        new = dict(id="new", status="open", notes=[note(600, 1)])
        self.item["discussions"].append(new)
        register_thread(self.review, 1, "new", 600)
        self.start()
        self.issue()
        self.exhaust("threads", "threads2", limit=1, prior=2)
        self.review.release(1, self.token)
        new["status"] = "resolved"
        resumed = self.start()
        self.assertEqual(resumed["next_action"], "reconcile")
        self.assertEqual(resumed["review_plan"]["budget"]["threads"],
                         {old["id"]: 3, "new": 1})
        old["notes"].append(note(601, 2, body="Please reconsider"))
        with self.assertRaisesRegex(ValueError, "recheck"):
            self.complete()

    def test_kernel_and_threads_retry_together_after_a_push(self):
        access = self.repeat(scope="kernel")
        self.assertCountEqual(access, ["code", "tests", "kernel", "threads"])
        for path in access.values():
            self.assertIn("O-1", [row["id"] for row in self.request(path, "list")])
        self.record("code")
        self.review.interrupt(1, self.token, self.files["kernel"].stem)
        self.review.interrupt(1, self.token, self.files["threads"].stem)
        self.record("tests")
        self.review.release(1, self.token)
        snap = self.start()
        self.assertEqual(snap["ready_roles"], ["kernel", "threads"])
        self.assertEqual(snap["interruptions"], {"kernel": 1, "threads": 1})
        self.assertEqual(snap["file_interruptions"], 1)
        self.issue()
        self.record("kernel")
        self.record_threads()
        self.assertEqual(self.complete()["completeness"], "complete")
        self.item["version"] = version(22, head="third")
        self.start()
        update = self.review.review_passes(1, self.token, scope="kernel")
        self.assertEqual(update["interruptions"], {})
        self.assertEqual(update["file_interruptions"], 1)
        self.assertEqual(update["ready_roles"], ["code", "tests", "kernel", "threads"])

    def test_push_does_not_inherit_coverage_from_a_numbered_reviewer(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="standard", extras=["code=other"])
        access = self.issue()
        self.record("tests")
        self.record("code2")
        self.review.interrupt(1, self.token, access["code"].stem)
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="next")
        self.assertEqual(self.start()["completed_roles"], [])
        self.review.release(1, self.token)
        self.assertEqual(self.start()["completed_roles"], [])

    def test_empty_codex_state_does_not_prevent_native_submission(self):
        with patch.dict(os.environ, CODEX_THREAD_ID="00000000-0000-0000-0000-000000000001",
                        CODEX_SQLITE_HOME=str(self.home)):
            self.review.release(1, self.token)
            self.start()
            self.issue()
            self.record("code")

    def test_blank_external_answer_retains_verified_usage_without_coverage(self):
        self.review.release(1, self.token)
        self.token = self.review.claim(1, 20, again=True)["token"]
        with patch("ori.agents.kimi.cli.latest_model", return_value="kimi-code/k2"):
            self.review.review_passes(1, self.token, scope="standard", extras=["code=kimi"])
        path = self.issue()["code2"]
        self.request(path, "add", finding=OBSERVATION)
        model = "kimi-code/k2"
        wire = self.home / "sessions/example/session_test/agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        wire.write_text(
            json.dumps(dict(type="profile.bind", modelAlias=model, thinkingEffort="high")) + "\n"
            + json.dumps(dict(type="usage.record", model=model, usage=dict(output=7))) + "\n"
        )
        events = [dict(role="assistant", content=""), dict(role="assistant", content=[]),
                  dict(type="session.resume_hint", session_id="session_test")]
        stream = "".join(json.dumps(event) + "\n" for event in events)
        with (
            patch("ori.agents.kimi.cli.prepare", return_value=(
                ["cat"], stream, lambda log: session.response(log, self.home, model, "high")
            )),
            self.assertRaisesRegex(CheckError, "missing task response"),
        ):
            tasks.run_external(self.review, 1, self.token, path.stem)
        self.review.interrupt(1, self.token, path.stem)
        self.review.release(1, self.token)
        self.assertNotIn("code2", self.start()["completed_roles"])
        saved, = self.db.execute("SELECT usage FROM attempts WHERE id=?", (path.stem,)).fetchone()
        usage = json.loads(saved)
        self.assertEqual((usage["model"], usage["session"]), (model, "session_test"))
        self.assertEqual(usage["tokens"], {"output": 7})
        self.assertEqual(usage["models"], [model])
        self.assertEqual(self.review.journal(1)["entries"]["O-1"]["models"], [model])

    def test_release_recovers_receipt_after_launcher_stops_before_recording_usage(self):
        self.review.release(1, self.token)
        self.token = self.review.claim(1, 20, again=True)["token"]
        with patch("ori.agents.kimi.cli.latest_model", return_value="kimi-code/k2"):
            self.review.review_passes(1, self.token, scope="standard", extras=["code=kimi"])
        checkout = self.home / "linked"
        with patch.object(self.api, "repo", checkout):
            path = self.issue()["code2"]
        self.request(path, "add", finding=OBSERVATION)
        usage = dict(model="kimi-code/k2", effort="high", session="session_test",
                     execution_seconds=3, tokens={"output": 7})
        with (
            patch("ori.agents.kimi.cli.prepare", return_value=(
                ["cat"], "output", lambda log: ("report", usage)
            )) as prepare,
            patch.object(tasks, "record_usage", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            tasks.run_external(self.review, 1, self.token, path.stem)
        self.assertEqual(prepare.call_args.args[-1]["review_repository"], str(checkout))
        self.review.release(1, self.token)
        self.assertNotIn("code2", self.start()["completed_roles"])
        status, saved = self.db.execute(
            "SELECT status,usage FROM attempts WHERE id=?", (path.stem,)
        ).fetchone()
        self.assertEqual(status, "paused")
        self.assertEqual(json.loads(saved), dict(usage, models=[usage["model"]]))
        self.assertEqual(self.review.journal(1)["entries"]["O-1"]["models"], [usage["model"]])

    def test_invalid_external_report_retains_the_usage_and_only_credits_the_retry(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        with patch("ori.agents.kimi.cli.latest_model", return_value="kimi-code/k2"):
            self.review.review_passes(1, self.token, scope="standard", extras=["code=kimi"])
        path = self.issue()["code2"]
        self.request(path, "add", finding=OBSERVATION)
        usage = dict(model="kimi-code/k2", session="one", execution_seconds=3, tokens={"input": 7})
        with patch.object(tasks.execution, "invoke", return_value=("bad", usage)):
            with self.assertRaises(json.JSONDecodeError):
                tasks.run_external(self.review, 1, self.token, path.stem)
        self.review.interrupt(1, self.token, path.stem)
        self.review.release(1, self.token)
        claim = self.start()
        self.assertNotIn("code2", claim["completed_roles"])
        retry = self.issue()["code2"]
        report = json.dumps(dict(ids=[], coverage=dict(reviewed=["a.c"])))
        retry_usage = dict(usage, session="two")
        with patch.object(tasks.execution, "invoke", return_value=(report, retry_usage)):
            tasks.run_external(self.review, 1, self.token, retry.stem)
        status, saved, seconds = self.db.execute(
            "SELECT status,usage,execution_seconds FROM attempts WHERE id=?", (path.stem,)
        ).fetchone()
        expected = dict(usage, models=[usage["model"]])
        self.assertEqual((status, json.loads(saved), seconds), ("paused", expected, 3))
        with patch.object(stats, "journals", return_value=[self.db]):
            model = stats.run("app", "review", 1)["models"][usage["model"]]
        self.assertEqual((model["metered"], model["tokens"]["input"]), (2, 14))
        self.assertEqual(self.review.journal(1)["entries"]["O-1"]["models"], [usage["model"]])

    def test_recover_one_replica_without_leaking_peer_evidence(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="standard", extras=["code=other"])
        inputs = dict(instructions="Verify ordering.\nKeep this wording.", intent="Order reads.")
        project = fixture("app")
        batch = tasks.prepare(self.review, 1, self.token, project, inputs)
        issued = {t["slot"]: t for t in batch["tasks"]}
        self.assertEqual(set(issued), {"code", "tests", "code2"})
        first, second = issued["code"], issued["code2"]
        self.assertEqual(first["role"], second["role"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["dispatch"]["reasoning_effort"], "xhigh")
        self.assertEqual(second["dispatch"]["model"], "other")
        self.assertEqual(batch["assigned_paths"]["code2"], ["a.c"])
        receipt = self.request(Path(first["assignment"]), "add", finding=OBSERVATION)
        other = dict(OBSERVATION, cause="second cause")
        self.request(Path(second["assignment"]), "add", finding=other)
        self.review.interrupt(1, self.token, second["attempt"])
        self.review.review_passes(1, self.token, attempt=first["attempt"], agent="first",
                                  ids=[receipt["id"]], coverage=dict(reviewed=["a.c"]))
        self.record("tests")
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code2"])
        with self.assertRaisesRegex(ValueError, "cannot change"):
            tasks.prepare(self.review, 1, self.token, project, dict(instructions="Different"))
        fresh, = tasks.prepare(self.review, 1, self.token, project, {})["tasks"]
        self.assertEqual(fresh["id"], second["id"])
        self.assertNotEqual(fresh["attempt"], second["attempt"])
        self.assertEqual(fresh["dispatch"]["model"], "other")
        self.assertIn(inputs["instructions"], Path(fresh["prompt"]).read_text())
        visible, = self.request(Path(fresh["assignment"]), "list")
        self.assertEqual(visible["cause"], "second cause")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.review.review_passes(1, self.token, attempt=second["attempt"], agent="late",
                                      ids=[], coverage=dict(reviewed=["a.c"]))
        with self.assertRaisesRegex(ValueError, "stale"):
            self.review.interrupt(1, self.token, second["attempt"])
        step = self.review.review_passes(1, self.token, attempt=fresh["attempt"], agent="fresh",
                                         ids=[], coverage=dict(reviewed=["a.c"]))
        self.assertEqual(step["next_action"], "triage")
        self.assertEqual(step["file_coverage"]["reviewed"], 1)
        self.assertCountEqual(step["pending_candidates"], ["O-1", "O-2"])
        response, report = self.db.execute("""
            SELECT a.response,s.report FROM attempts a JOIN assignments s ON s.id=a.assignment
            WHERE a.id=?
        """, (fresh["attempt"],)).fetchone()
        self.assertEqual(json.loads(response)["ids"], [])
        self.assertEqual(json.loads(response)["findings"], [])
        self.assertEqual(len(json.loads(report)["ids"]), 1)
        self.assertEqual(len(self.review.journal(1)["entries"]), 2)
        self.assertEqual(self.db.execute(
            "SELECT number,status FROM attempts WHERE assignment=? ORDER BY number",
            (second["id"],),
        ).fetchall(), [(1, "paused"), (2, "completed")])
        self.assertEqual(self.db.execute("""
            SELECT r.request,a.model,o.source,json_extract(o.provenance, '$.attempt')
            FROM observations o JOIN assignments a ON a.id=o.assignment
            JOIN runs r ON r.id=a.run WHERE a.slot='code2'
        """).fetchone(), (inputs["instructions"], "other", "review", second["attempt"]))

    def instructed_review(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, again=True)["token"]
        self.review.review_passes(1, self.token, scope="standard")
        inputs = dict(instructions="Verify ordering.", intent="Original goal.")
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), inputs)
        return Path(batch["tasks"][0]["assignment"])

    def skip_code(self, *ids):
        submit(self.review, 1, self.token, role="code", agent="worker", ids=list(ids),
               coverage=dict(reviewed=[], skipped={"a.c": "No build tree"}))
        self.record("tests")

    def check_refreshed_brief(self):
        project = fixture("app")
        batch = tasks.prepare(self.review, 1, self.token, project, dict(intent="Revised goal."))
        prompt = Path(batch["tasks"][0]["prompt"]).read_text()
        self.assertIn("Verify ordering.", prompt)
        self.assertIn("Revised goal.", prompt)
        self.assertNotIn("Original goal.", prompt)
        with self.assertRaisesRegex(ValueError, "cannot change"):
            tasks.prepare(self.review, 1, self.token, project, dict(intent="Another goal."))

    def test_amended_resume_accepts_new_intent_once(self):
        self.instructed_review()
        self.record("tests")
        self.amend(21, head="amended")
        self.check_refreshed_brief()

    def test_retry_after_amend_pins_the_new_intent(self):
        self.instructed_review()
        self.skip_code()
        self.complete()
        self.item["version"] = version(21, head="amended")
        with patch("ori.mr.review.revision.equivalent", return_value=True):
            self.assertEqual(self.review.retry(1)["roles"], ["code"])
        self.start()
        self.check_refreshed_brief()

    def test_closure_on_equivalent_head_drops_the_old_file_intent(self):
        self.instructed_review()
        self.skip_code()
        peer = self.add_peer()
        seen = self.review.show(1, self.token)["discussions"][-1]["seen_at"]
        self.review.update_thread(1, self.token, "peer", seen_at=seen, verdict=dict(
            status="unchanged", evidence="trace", remaining="lag"))
        self.complete()
        self.item["version"] = version(21, head="amended")
        peer["status"] = "resolved"
        with patch("ori.mr.review.revision.equivalent", return_value=True):
            self.assertEqual(self.start()["action"], "follow_up")
        self.complete()
        self.assertEqual(self.review.retry(1)["roles"], ["code"])
        self.start()
        self.check_refreshed_brief()

    def test_retry_after_patch_change_preserves_instructions(self):
        self.instructed_review()
        self.skip_code()
        self.complete()
        self.item["version"] = version(21, head="changed")
        self.assertTrue(self.review.retry(1)["queued"])
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        self.check_refreshed_brief()

    def test_retry_preserves_distinct_file_and_follow_up_instructions(self):
        self.instructed_review()
        self.skip_code()
        self.complete()
        self.item["discussions"].append(dict(id="a", status="open", notes=[note(600, 1)]))
        register_thread(self.review, 1, "a", 600)
        self.start()
        project = fixture("app")
        batch = tasks.prepare(self.review, 1, self.token, project,
                              dict(instructions="Check the new trace."))
        self.save_thread(Path(batch["tasks"][0]["assignment"]), "a", "unverified")
        submit(self.review, 1, self.token, role="threads", agent="t", ids=[])
        self.complete()
        self.assertEqual(self.review.retry(1)["roles"], ["code", "threads"])
        self.start()
        batch = tasks.prepare(self.review, 1, self.token, project, {})
        prompts = {task["role"]: Path(task["prompt"]).read_text() for task in batch["tasks"]}
        self.assertIn("Verify ordering.", prompts["code"])
        self.assertIn("Check the new trace.", prompts["threads"])
        self.assertNotIn("Check the new trace.", prompts["code"])

    def test_dispatch_refreshes_the_partial_report_after_late_publication(self):
        key = self.request(self.access["code"], "add", finding=OBSERVATION)["id"]
        self.skip_code(key)
        self.confirm()
        self.assertFalse(publication.publish_ready(self.review, 1, self.token)["note_due"])
        self.assertEqual(self.complete()["outcome"], "partial")
        before = json.dumps(self.item["discussions"])
        self.review.retry(1)
        self.assertEqual(json.dumps(self.item["discussions"]), before)
        self.start()
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        self.assertTrue(batch["note_due"])
        self.assertIn("status_note", publication.publish_ready(self.review, 1, self.token))
        self.assertNotEqual(json.dumps(self.item["discussions"]), before)

    def test_push_carries_unreported_observation_and_original_instructions(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="standard")
        project = fixture("app")
        inputs = dict(instructions="Only ordering.", intent="first version")
        task = tasks.prepare(self.review, 1, self.token, project, inputs)["tasks"][0]
        self.request(Path(task["assignment"]), "add", finding=OBSERVATION)
        self.item["version"] = version(21, head="replacement")
        self.review.release(1, self.token)
        self.start()
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["pending_candidates"], ["O-1"])
        self.assertEqual(step["completed_roles"], [])
        self.assertEqual(step["carried_candidates"]["O-1"]["version"], version(20))
        fresh = tasks.prepare(self.review, 1, self.token, project, dict(intent="amended"))
        text = Path(fresh["tasks"][0]["prompt"]).read_text()
        self.assertIn(inputs["instructions"], text)
        self.assertNotIn(inputs["intent"], text)
        self.assertIn("amended", text)
        self.assertEqual(self.db.execute("SELECT count(*) FROM observations").fetchone()[0], 1)
        self.assertEqual(len(self.review.journal(1)["entries"]["O-1"]["history"]), 2)

    def test_controller_imports_once_and_sends_observations_to_triage(self):
        code, tests = self.access["code"], self.access["tests"]
        with self.db:
            self.db.execute("BEGIN EXCLUSIVE")
            key = self.cli(code, "add", finding=OBSERVATION)["id"]
            self.assertIsNone(self.db.execute("SELECT 1 FROM observations").fetchone())
        for _ in range(2):
            self.assertEqual(list(self.review.journal(1)["entries"]), ["O-1"])
        self.assertEqual(self.cli(tests, "list")["items"], [])
        self.cli(tests, "assess", "O-1", "rejected", "--reason", "mine", expected=1)
        self.cli(tests, "close", "F-1", "--reason", "mine", expected=1)
        self.cli(tests, "show", "O-1", expected=2)
        self.record("code", key)
        self.assertFalse(code.exists())
        self.record("tests")
        self.assertEqual(self.review.show(1, self.token)["next_action"], "triage")
        self.assertEqual(self.triage()["task"]["versions"], ["O-1"])

    def test_release_returns_checkpoint_errors_when_diagnostics_cannot_be_saved(self):
        root = self.review.state.directory / "review-tasks"
        root.rename(self.home / "saved")
        target = self.home / "untouched"
        target.mkdir()
        root.symlink_to(target)
        released = self.review.release(1, self.token)
        self.assertTrue(released["released"])
        self.assertIn("tests", released["checkpoint_errors"])
        self.assertIn("linked review workspace", released["cleanup_warning"])
        self.assertFalse(list(target.iterdir()))

    def test_release_recovers_intact_peer_when_one_directory_is_missing(self):
        self.cli(self.access["code"], "add", finding=OBSERVATION)
        shutil.rmtree(self.access["tests"].parent)
        released = self.review.release(1, self.token)
        self.assertTrue(released["released"])
        self.assertIn("tests", released["checkpoint_errors"])
        claim = self.start()
        self.assertFalse(claim["completed_roles"])
        self.assertEqual(len(claim["pending_candidates"]), 1)

    def test_release_preserves_damaged_path_and_recovers_intact_peer(self):
        self.cli(self.access["code"], "add", finding=OBSERVATION)
        path = self.access["tests"].parent
        shutil.rmtree(path)
        path.write_text("damaged")
        released = self.review.release(1, self.token)
        self.assertIn("tests", released["checkpoint_errors"])
        claim = self.start()
        self.assertFalse(claim["completed_roles"])
        self.assertEqual(len(claim["pending_candidates"]), 1)
        warning, = claim["review_plan"]["recovery_warnings"]
        self.assertEqual(warning["role"], "tests")
        self.assertEqual(path.read_text(), "damaged")

    def test_repeat_with_same_token_keeps_damaged_full_review_checkpoint(self):
        self.repeat(with_threads=False)
        self.review.promote_full(1, self.token)
        self.review.review_passes(1, self.token, scope="standard")
        code = self.issue()["code"]
        broken = code.parent / "observations/broken.json"
        broken.write_text("{")
        self.review.claim(1, 21, repeat=True, token=self.token)
        self.review.release(1, self.token)
        self.assertEqual(broken.read_text(), "{")
        diagnostic, = code.parent.parent.glob("*.errors.json")
        self.assertIn("broken.json", diagnostic.read_text())

    def test_promotion_starts_a_new_round_without_resetting_failures(self):
        access = self.repeat()
        for role in ("code", "threads"):
            self.review.interrupt(1, self.token, access[role].stem)
        self.review.promote_full(1, self.token)
        self.review.review_passes(1, self.token, scope="standard")
        access = self.issue()
        for role in ("code", "threads"):
            self.review.interrupt(1, self.token, access[role].stem)
        plan = self.review.state.current_claim(1)[1]
        self.assertEqual(self.review.show(1, self.token)["file_interruptions"], 2)
        self.assertEqual(plan["budget"]["threads"], {self.item["discussions"][0]["id"]: 2})

    def test_promotion_keeps_the_damaged_code_checkpoint(self):
        code = self.repeat()["code"]
        broken = code.parent / "observations/broken.json"
        broken.write_text("{")
        self.review.promote_full(1, self.token)
        self.review.release(1, self.token)
        self.assertEqual(broken.read_text(), "{")
        diagnostic, = code.parent.parent.glob("*.errors.json")
        self.assertIn("broken.json", diagnostic.read_text())

    def test_checkpoint_scan_rejects_a_link_and_preserves_a_peer(self):
        path = self.access["tests"].parent / "observations"
        path.rmdir()
        path.symlink_to(self.home)
        self.cli(self.access["code"], "add", finding=OBSERVATION)
        released = self.review.release(1, self.token)
        self.assertIn("tests", released["checkpoint_errors"])
        self.assertTrue(path.is_symlink())
        self.assertEqual(len(self.start()["pending_candidates"]), 1)

    def test_regular_file_in_place_of_observations_survives_release(self):
        path = self.access["tests"].parent / "observations"
        path.rmdir()
        path.write_text("damaged")
        self.cli(self.access["code"], "add", finding=OBSERVATION)
        released = self.review.release(1, self.token)
        self.assertIn("tests", released["checkpoint_errors"])
        self.assertEqual(len(self.start()["pending_candidates"]), 1)
        self.assertEqual(path.read_text(), "damaged")

    def test_progress_preserves_model_for_an_existing_peer_receipt(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.request(self.access["tests"], "add", finding=dict(OBSERVATION, cause="peer"))
        self.confirm()
        self.assertTrue(publication.publish_ready(self.review, 1, self.token)["note_due"])
        with patch("ori.mr.review.evidence.runs.reviewer_turn",
                   return_value=("running", "progress-model")):
            publication.publish_ready(self.review, 1, self.token)
        self.confirm("O-2", dict(finding=dict(priority="low", body="Missing test.")))
        passes = self.review.state.current_claim(1)[1]["passes"]
        self.assertEqual(passes["ready"]["models"], ["progress-model"])

    def test_progress_note_keeps_a_peer_receipt_from_refresh(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.assertTrue(publication.publish_ready(self.review, 1, self.token)["note_due"])
        refresh = publication.notes.refresh

        def add_during_refresh(*args):
            self.request(self.access["tests"], "add", finding=dict(OBSERVATION, cause="peer"))
            return refresh(*args)

        with patch.object(publication.notes, "refresh", side_effect=add_during_refresh):
            publication.publish_ready(self.review, 1, self.token)
        self.assertEqual(self.review.show(1, self.token)["pending_candidates"], ["O-2"])
        self.assertTrue(self.review.release(1, self.token)["released"])
        self.assertEqual(len(self.review.journal(1)["entries"]), 2)

    def test_takeover_retains_checkpoint_diagnostics_separately(self):
        code = self.access["code"]
        self.cli(code, "add", finding=OBSERVATION)
        broken = code.parent / "observations/broken.json"
        broken.write_text("{")
        with self.db:
            self.db.execute("UPDATE claims SET expires=0")
        claim = self.start()
        self.assertEqual(len(claim["pending_candidates"]), 1)
        plan = claim["review_plan"]
        self.assertNotIn("checkpoint_errors", plan)
        warning, = plan["recovery_warnings"]
        self.assertEqual(warning["assignment"], str(code))
        self.assertIn("broken.json", warning["errors"][0])
        self.assertTrue(broken.exists())

    def test_rejected_interruption_never_extends_a_grant_past_the_claim(self):
        self.record("code")
        path = self.access["tests"]
        with patch("time.time", return_value=json.loads(path.read_text())["expires"] - 5):
            with self.assertRaisesRegex(ValueError, "issued reviewer"):
                self.review.interrupt(1, self.token, self.access["code"].stem)
        expires, _ = self.review.state.current_claim(1)
        self.assertLessEqual(json.loads(path.read_text())["expires"], expires)

    def test_late_input_checks_the_grant_after_reading(self):
        from argparse import Namespace

        from ori.investigation import commands

        path = self.access["code"]
        args = Namespace(action="add", journal_assignment=path)

        def read():
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            self.review.interrupt(1, self.token, self.access["code"].stem)
            return json.dumps(OBSERVATION)

        with patch("sys.stdin.read", side_effect=read):
            with self.assertRaisesRegex(ValueError, "inactive"):
                commands.dispatch(args)

    def test_release_drains_unreported_evidence_and_revokes_access(self):
        code = self.access["code"]
        self.cli(code, "add", finding=OBSERVATION)
        self.assertTrue(self.review.release(1, self.token)["released"])
        self.cli(code, "list", expected=2)
        claim = self.start()
        self.assertEqual(claim["completed_roles"], [])
        self.assertEqual(claim["pending_candidates"], ["O-1"])
        fresh = self.issue()
        self.assertEqual(self.cli(fresh["tests"], "list")["items"], [])
        self.assertEqual(self.cli(fresh["code"], "list")["items"][0]["id"], "O-1")

    def test_invalid_checkpoint_is_diagnosed_alongside_valid_evidence(self):
        code = self.access["code"]
        key = self.cli(code, "add", finding=OBSERVATION)["id"]
        broken = code.parent / "observations/broken.json"
        broken.write_text("{")
        state = self.review.journal(1)
        self.assertIn("broken.json", state["checkpoint_errors"]["code"][0])
        self.assertEqual(list(state["entries"]), ["O-1"])
        with self.assertRaisesRegex(ValueError, "invalid checkpoints"):
            self.record("code", key)
        broken.unlink()
        self.record("code", key)
        self.assertEqual(list(self.review.journal(1)["entries"]), ["O-1"])
