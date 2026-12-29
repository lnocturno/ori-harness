"""Private observations, publication recovery and completion across review workers."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ori.investigation import journal as private
from ori.mr.review import publication, tasks, workspace
from ori.mr.review.session import Review
from tests.cli.test_mr_github import INLINE, MESSAGES, Fixture
from tests.cli.test_mr_monitor import FakeGitLab, note, ori_monitor, register_thread, version
from tests.fixture_projects import fixture

OBSERVATION = dict(location="a.c:4", cause="lag ignored", trigger="read", effect="stale data",
                   evidence=["base:a.c:4 checks lag", "head:a.c:4 omits the check"])
DRAFT = dict(finding=dict(priority="high", body="A stale read can escape."))


class PartialReview(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home)))
        self.api = FakeGitLab()
        self.item = self.api.add(1)
        changes = [("a.c", "a.c")]
        self.enterContext(patch("ori.mr.review.passes.changed_files", return_value=changes))
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        self.access = self.issue()

    def start(self):
        self.db = self.enterContext(closing(sqlite3.connect(self.home / "journal")))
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
            self.files[task["role"]] = path
            assignment = json.loads(path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(assignment["role"], "reviewer")
            self.assertNotIn("database", assignment)
            self.assertNotIn(self.token, path.read_text())
            result[task["role"]] = path
        return result

    def request(self, path, *args, **kwargs):
        with private.access(path) as grant:
            self.assertEqual(grant["role"], "reviewer")
            return workspace.request(path.parent, *args, **kwargs)

    def confirm(self, candidate="code-1", draft=DRAFT):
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
        self.assertEqual(self.review.show(1, self.token)["pending_candidates"], ["code-1"])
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
        self.assertEqual(resumed["pending_candidates"], ["code-1"])
        self.assertEqual(resumed["completed_roles"], [])
        self.assertEqual(resumed["file_coverage"]["reviewed"], 0)
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        self.assertEqual(self.item["discussions"], [])
        fresh = self.issue()
        self.assertEqual(self.request(fresh["code"], "show", "R-1")["finding"], OBSERVATION)
        with self.assertRaises(ValueError):
            self.request(code, "list")
        self.review.review_passes(1, self.token, role="code", agent="reviewer", ids=[],
                                  coverage=dict(reviewed=["a.c"]))
        with self.assertRaises(ValueError):
            self.request(fresh["code"], "add", finding=OBSERVATION)
        self.assertEqual(self.review.show(1, self.token)["pending_candidates"], ["code-1"])

    def publish_batch(self):
        receipt = publication.publish_ready(self.review, 1, self.token)
        self.assertTrue(receipt["note_due"])
        return receipt | publication.publish_ready(self.review, 1, self.token)

    def test_interrupted_attempt_keeps_models_and_resumed_checks_replace_retry_icons(self):
        def observe(owner, path):
            if path.startswith("/root/code_"):
                return "running", "model-code"
            return "interrupted", "model-tests"

        with patch("ori.mr.review.evidence.runs.reviewer_turn", side_effect=observe):
            self.request(self.access["code"], "add", finding=OBSERVATION)
            self.review.release(1, self.token, ended_roles=["code", "tests"])
        entry = self.review.journal(1)["entries"]["R-1"]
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
        self.assertIn("| Первый проход | ❌ Code (1/3) · ❌ Tests (1/3) |", report["body"])
        self.assertIn("| Series | ⏳ Не начата |", report["body"])
        self.assertIn("| Далее | 🔄 Автоповтор · Code, Tests |", report["body"])
        self.assertEqual(report["body"].count("🔄"), 1)

        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        self.assertTrue(batch["note_due"])
        with patch("ori.mr.review.evidence.runs.reviewer_turn",
                   side_effect=[("running", "model-retry"), None]):
            update = publication.publish_ready(self.review, 1, self.token)
        self.assertEqual(update["status_note"], status)
        self.assertIn("| Первый проход | 🔵 Code · ⏳ Tests |", report["body"])
        self.assertNotIn("🔄", report["body"])
        self.record("code")
        self.record("tests")
        self.issue()
        self.review.interrupt(1, self.token, "series")
        publication.publish_ready(self.review, 1, self.token)
        self.assertIn("| Первый проход | ✅ Code · ✅ Tests |", report["body"])
        self.assertIn("| Series | ❌ Проверка прервана (1/4) |", report["body"])
        self.assertIn("| Далее | 🔄 Автоповтор · Series |", report["body"])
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
        for role in ("code", "tests", "series"):
            self.review.review_passes(1, self.token, role=role, agent=role, findings=[],
                                      coverage=dict(reviewed=["a.c"]))
        self.assertEqual(list(self.issue()), ["threads"])
        self.record_threads()
        self.complete()
        thread, = self.item["discussions"]
        self.assertFalse(self.review.show(1)["review_needed"])
        self.assertEqual(thread["status"], "open")

    def test_resume_delivery_without_crediting_unfinished_passes(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.assertEqual(self.confirm()["id"], "R-1")
        self.assertEqual(self.item["discussions"], [])
        self.review.release(1, self.token)
        self.assertTrue(self.start()["publication_due"])
        receipt = self.publish_batch()
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        thread, status = self.item["discussions"]
        self.assertEqual(receipt["discussion"], thread["id"])
        body = status["notes"][0]["body"]
        self.assertIn("| Первый проход | ⏳ Code · ⏳ Tests |", body)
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
        for role, paths in (("code", ["a.c"]), ("tests", [])):
            self.review.review_passes(1, self.token, role=role, agent=role,
                                      ids=[receipt_id] if role == "tests" else [],
                                      coverage=dict(reviewed=paths))
        self.confirm("tests-1", dict(finding=dict(priority="low", body="Missing test.")))
        second = self.publish_batch()
        self.assertNotEqual(second["status_note"], receipt["status_note"])
        self.assertNotIn(status, self.item["discussions"])
        status = self.item["discussions"][-1]
        self.assertEqual(status["notes"][0]["id"], second["status_note"])
        self.assertIn("| Series | ⏳ Не начата |", status["notes"][0]["body"])
        self.assertIn("| Замечания | Открыто 2 · [1](mr/1#note_100) "
                      "[2](mr/1#note_102) |", status["notes"][0]["body"])
        series = self.issue()["series"]
        self.assertEqual(len(self.request(series, "search", "lag ignored")), 1)
        self.review.review_passes(1, self.token, role="series", agent="series", ids=[],
                                  coverage=dict(reviewed=["a.c"]))
        snap = self.review.show(1, self.token)
        end = self.review.complete(1, 20, self.token, snap["threads_at"])
        self.assertIsNone(end["completion_note_id"])
        self.assertEqual([d["status"] for d in self.item["discussions"]], ["open", "open"])
        self.assertFalse(self.review.show(1)["review_needed"])
        history = self.review.journal(1)["entries"]["R-1"]["history"]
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
        for role in ("code", "tests", "series"):
            self.review.review_passes(1, token, role=role, agent=role, findings=[],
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
            self.confirm("tests-1")
        self.review.decide(1, self.token, {"tests-1": dict(status="duplicate", candidate="code-1")})
        self.assertEqual(publication.publish_ready(self.review, 1, self.token), {})
        self.review.review_passes(1, self.token, role="tests", agent="t", ids=[saved["id"]],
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
        history = self.review.journal(1)["entries"]["R-1"]["history"]
        self.assertEqual([r["decision"]["status"] for r in history], ["confirmed", "pending"])

    def test_new_reviewer_model_does_not_change_finding_identity(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        receipt = self.publish_batch()
        saved = self.request(self.access["tests"], "add", finding=OBSERVATION)
        self.review.review_passes(1, self.token, role="tests", agent="t", ids=[saved["id"]],
                                  coverage=dict(reviewed=[]), models=["model-v1"])
        with self.assertRaisesRegex(ValueError, "already published"):
            self.confirm("tests-1")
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
        decision = self.review.journal(1)["entries"]["R-1"]["history"][0]["decision"]
        self.assertEqual(decision["status"], "published")
        self.assertEqual(decision["discussion"], thread["id"])
        self.assertFalse(self.start()["pending_publications"])
        plan = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(plan["pending_candidates"], [])
        history = self.review.journal(1)["entries"]["R-1"]["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["decision"]["reason"], "Compared base and head.")
        self.assertEqual(history[0]["decision"]["root_note"], thread["notes"][0]["id"])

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
        for ids in ([], [saved["id"]], [key, key], ["R-2"]):
            with self.assertRaisesRegex(ValueError, "journal ID"):
                self.record("code", *ids)
        self.record("code", key)
        self.assertEqual(self.review.show(1, self.token)["ready_roles"], ["series"])

    def test_interrupted_batch_recovers_one_note_after_all_threads(self):
        for role in ("code", "tests"):
            self.request(self.access[role], "add", finding=dict(OBSERVATION, cause=role))
            self.confirm(f"{role}-1", dict(finding=dict(priority="high", body=f"Check {role}.")))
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
        self.confirm("tests-1", dict(finding=dict(priority="low", body="Missing test.")))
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
        self.issue()
        self.record("series")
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
        review.review_passes(1, token, role="code", agent="agent", findings=[OBSERVATION],
                             models=["model-code"], coverage=dict(reviewed=["a.c"]))
        snap = review.show(1, token)
        with patch("ori.mr.review.anchors.unique_line", return_value=1):
            publication.confirm(review, 1, token, snap["discussion_at"], "code-1",
                                "Verified", INLINE)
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
        self.assertEqual(entries["R-1"]["models"], ["model-code"])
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
        self.review.review_passes(1, self.token, role=role, agent=role, ids=list(ids),
                                  coverage=dict(reviewed=[] if role == "tests" else ["a.c"]))

    def complete(self):
        snap = self.review.show(1, self.token)
        return self.review.complete(1, snap["version"]["id"], self.token, snap["threads_at"])

    def repeat(self, with_threads=True):
        ids = []
        if with_threads:
            ids.append(self.request(self.access["code"], "add", finding=OBSERVATION)["id"])
        self.record("code", *ids)
        self.record("tests")
        self.issue()
        self.record("series")
        if with_threads:
            self.confirm()
            publication.publish_ready(self.review, 1, self.token)
        self.complete()
        self.item["version"] = version(21, head="second")
        self.start()
        self.review.review_passes(1, self.token, scope="standard")
        return self.issue()

    def test_series_can_succeed_on_attempt_six_after_retrying_standard_code(self):
        self.record("tests")
        first = self.review.interrupt(1, self.token, "code")
        self.assertEqual(first["pending_roles"], ["code", "series"])
        self.assertFalse(first["waived_roles"])
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["code"])
        self.issue()
        self.record("code")
        for _ in range(3):
            self.issue()
            self.review.interrupt(1, self.token, "series")
            with self.assertRaisesRegex(ValueError, "missing reviewer results: series"):
                self.complete()
            self.review.release(1, self.token)
            self.assertEqual(self.start()["ready_roles"], ["series"])
        self.assertFalse(self.item["discussions"])
        self.issue()
        self.record("series")
        self.assertEqual(self.complete()["completeness"], "complete")

    def exhaust(self, *roles, limit=6):
        for attempt in range(1, limit + 1):
            for role in roles:
                for _ in range(2):
                    step = self.review.interrupt(1, self.token, role)
                    self.assertEqual(step["interruptions"][role], attempt)
            if attempt < limit:
                self.assertEqual(step["next_action"], "stop")
                self.review.release(1, self.token)
                self.assertCountEqual(self.start()["ready_roles"], roles)
                self.issue()
        return step

    def test_series_runs_after_every_first_round_role_exhausts_its_budget(self):
        self.review.release(1, self.token)
        self.token = self.review.start(1, 20, again=True)["token"]
        self.review.review_passes(1, self.token, scope="kernel")
        self.issue()
        first = ["code", "tests", "kernel"]
        step = self.exhaust(*first, limit=3)
        self.assertCountEqual(step["waived_roles"], first)
        self.assertEqual(step["ready_roles"], ["series"])
        batch = tasks.prepare(self.review, 1, self.token, fixture("app"), {})
        prompt = Path(batch["tasks"][0]["prompt"]).read_text()
        payload = json.loads(prompt.split("## Review evidence\n\n")[1].split("\n\n## Expected")[0])
        self.assertCountEqual(payload["interrupted"], first)
        self.assertEqual(list(payload["unreviewed"]), ["a.c"])
        self.record("series")
        self.assertEqual(self.complete()["outcome"], "partial")
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("❌ Code (3/3) · ❌ Tests (3/3) · ❌ Kernel (3/3)", body)
        self.assertIn("Лимит попыток исчерпан", body)

    def verify_carried_gap(self):
        self.assertFalse(self.review.start(1)["claimed"])
        self.item["version"] = version(22, head="amended")
        self.start()
        with patch("ori.mr.review.passes.changed_files", side_effect=[[], [("a.c", "a.c")]]):
            step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["interruptions"], {})
        self.assertEqual(step["ready_roles"], ["series"])
        self.assertEqual(list(step["carried_paths"]), ["a.c"])
        self.assertEqual(step["assigned_paths"]["series"], ["a.c"])

    def test_exhausted_series_survives_release_and_carries_the_independent_pass(self):
        self.record("code")
        self.record("tests")
        self.issue()
        step = self.exhaust("series", limit=5)
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(step["waived_roles"], ["series"])
        self.review.release(1, self.token)
        self.assertEqual(self.start()["next_action"], "reconcile")
        result = self.complete()
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["file_coverage"]["reviewed"], 1)
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("Series | ❌ Проверка прервана (5/5)", body)
        self.assertIn("Лимит попыток исчерпан. Проверьте серию вручную.", body)
        self.verify_carried_gap()

    def test_solo_series_exhaustion_preserves_candidates_and_carries_the_gap(self):
        access = self.repeat(with_threads=False)
        self.request(access["series"], "add", finding=OBSERVATION)
        step = self.exhaust("series")
        self.assertEqual(step["next_action"], "reconcile")
        with self.assertRaisesRegex(ValueError, "pending candidate decisions"):
            self.complete()
        self.review.decide(1, self.token, {
            "series-1": dict(status="rejected", reason="caller already checks lag"),
        })
        self.assertEqual(self.complete()["outcome"], "partial")
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("Series | ❌ Проверка прервана (6/6)", body)
        self.assertIn("Лимит попыток исчерпан. Проверьте серию вручную.", body)
        self.verify_carried_gap()

    def test_failed_series_finishes_only_with_threads_and_carries_unreviewed_paths(self):
        self.repeat()
        snap = self.review.show(1, self.token)
        root = self.item["discussions"][0]
        tid = root["id"]
        self.review.interrupt(1, self.token, "series")
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            self.complete()
        verdict = dict(status="fixed", evidence="guard restored", remaining=None,
                       seen_at=snap["discussions"][0]["seen_at"])
        step = self.review.review_passes(1, self.token, role="threads", agent="t", ids=[],
                                         thread_verdicts={tid: verdict})
        self.assertEqual(step["waived_roles"], ["series"])
        self.assertEqual(step["next_action"], "reconcile")
        with self.assertRaisesRegex(ValueError, "resolve fixed threads"):
            self.complete()
        self.review.update_thread(1, self.token, tid)
        result = self.complete()
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(result["file_coverage"]["reviewed"], 0)
        self.assertFalse(self.review.start(1)["claimed"])
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Повторное ревью | 🟠 Завершено частично |", body)
        self.assertIn("| Threads | ✅ Все прежние треды ревьюера закрыты |", body)
        self.assertIn("| Series | ❌ Проверка прервана |", body)
        self.assertNotIn("a.c", body)
        self.item["version"] = version(22, head="third")
        self.start()
        with patch("ori.mr.review.passes.changed_files", side_effect=[[], [("a.c", "a.c")]]):
            next_plan = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(list(next_plan["carried_paths"]), ["a.c"])

    def test_series_only_review_requires_series(self):
        self.assertEqual(list(self.repeat(with_threads=False)), ["series"])
        with self.assertRaisesRegex(ValueError, "issued reviewer"):
            self.review.interrupt(1, self.token, "threads")
        self.review.interrupt(1, self.token, "series")
        with self.assertRaisesRegex(ValueError, "missing reviewer results: series"):
            self.complete()
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["series"])

    def test_three_threads_failures_leave_open_threads_and_end_automatic_retries(self):
        self.repeat()
        self.record("series")
        for attempt in range(1, 4):
            for _ in range(2):
                step = self.review.interrupt(1, self.token, "threads")
                self.assertEqual(step["interruptions"], {"threads": attempt})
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
        result = self.complete()
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(self.item["discussions"][0]["status"], "open")
        self.assertFalse(self.review.start(1)["claimed"])
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("❌ Исправления не подтверждены (3/3)", body)
        self.item["version"] = version(22, head="third")
        self.start()
        step = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(step["interruptions"], {})
        self.assertCountEqual(step["ready_roles"], ["threads", "series"])

    def test_both_interrupted_roles_end_at_six_and_preserve_pending_observations(self):
        access = self.repeat()
        for attempt in range(6):
            self.review.interrupt(1, self.token, "threads")
            if attempt == 5:
                self.request(access["series"], "add", finding=OBSERVATION)
            step = self.review.interrupt(1, self.token, "series")
            if attempt < 5:
                self.review.release(1, self.token)
                self.assertCountEqual(self.start()["ready_roles"], ["threads", "series"])
                access = self.issue()
        self.assertEqual(step["waived_roles"], ["series", "threads"])
        with self.assertRaisesRegex(ValueError, "pending candidate decisions"):
            self.complete()
        decision = dict(status="rejected", reason="caller already checks lag")
        self.review.decide(1, self.token, {"series-1": decision})
        self.assertEqual(self.complete()["completeness"], "partial")

    def test_three_failed_first_batches_reserve_three_series_attempts(self):
        for n in range(1, 4):
            self.review.interrupt(1, self.token, "code")
            step = self.review.interrupt(1, self.token, "tests")
            self.assertEqual(step["first_rounds"], n)
            self.review.release(1, self.token)
            expected = ["code", "tests"] if n < 3 else ["series"]
            self.assertEqual(self.start()["ready_roles"], expected)
            self.issue()
        step = self.exhaust("series", limit=3)
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(self.complete()["outcome"], "partial")
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("Series | ❌ Проверка прервана (3/3)", body)

    def test_resume_after_unstarted_batch_charges_only_terminal_results(self):
        self.review.release(1, self.token)
        self.assertEqual(self.start()["first_rounds"], 0)
        self.issue()
        self.record("code")
        self.review.release(1, self.token, ended_roles=["code", "tests"])
        next_batch = self.start()
        self.assertEqual(next_batch["first_rounds"], 1)
        self.assertEqual(next_batch["ready_roles"], ["tests"])

    def test_threads_stop_after_four_when_series_finishes_on_fourth_try(self):
        self.repeat()
        for attempt in range(1, 5):
            step = self.review.interrupt(1, self.token, "threads")
            self.assertEqual(step["next_action"], "wait")
            if attempt < 4:
                self.review.interrupt(1, self.token, "series")
                self.review.release(1, self.token)
                self.assertCountEqual(self.start()["ready_roles"], ["series", "threads"])
                self.issue()
        self.record("series")
        self.assertEqual(self.complete()["outcome"], "partial")
        body = self.item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("Исправления не подтверждены · попыток 4", body)
        self.assertNotIn("4/3", body)

    def record_threads(self):
        snap = self.review.show(1, self.token)
        ids = snap["review_plan"]["passes"]["thread_ids"]
        reports = {d["id"]: dict(status="unchanged", seen_at=d["seen_at"],
                                 remaining="lag", evidence="lag guard missing")
                   for d in snap["discussions"] if d["id"] in ids}
        return self.review.review_passes(1, self.token, role="threads", agent="worker",
                                         ids=[], thread_verdicts=reports)

    def test_push_after_publishing_before_first_series_still_owes_full_series(self):
        identity = self.request(self.access["code"], "add", finding=OBSERVATION)["id"]
        self.record("code", identity)
        self.record("tests")
        self.issue()
        self.review.interrupt(1, self.token, "series")
        self.confirm()
        self.publish_batch()
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="fix")
        start = self.start()
        self.assertEqual(start["previous_version"], version(20))
        with patch("ori.mr.review.passes.changed_files", side_effect=[
            [("a.c", "a.c"), ("stable.c", "stable.c")], [("a.c", "a.c")],
        ]):
            plan = self.review.review_passes(1, self.token, scope="standard")
        self.assertEqual(plan["assigned_paths"]["series"], ["a.c", "stable.c"])
        self.assertCountEqual(self.issue(), ["series", "threads"])
        self.record_threads()
        self.review.interrupt(1, self.token, "series")
        self.review.release(1, self.token)
        self.assertEqual(self.start()["ready_roles"], ["series"])

    def test_two_partial_updates_preserve_the_last_accepted_series_base(self):
        self.repeat()
        for n in (21, 22):
            self.review.interrupt(1, self.token, "series")
            self.record_threads()
            self.assertEqual(self.complete()["outcome"], "partial")
            self.item["version"] = version(n + 1, head=f"new{n}")
            start = self.start()
            self.assertEqual(start["previous_version"], version(20))
            self.review.review_passes(1, self.token, scope="standard")
            self.issue()
        self.record("series")
        self.record_threads()
        self.complete()
        self.assertEqual(self.review.state.checkpoint(1)["series_base"], self.item["version"])

    def test_reply_only_follow_up_preserves_series_and_limits_threads(self):
        self.repeat()
        self.record("series")
        self.record_threads()
        self.complete()
        thread = self.item["discussions"][0]
        thread["notes"].append(note(300, 2, body="Check again"))
        start = self.start()
        self.assertEqual(start["ready_roles"], ["threads"])
        self.issue()
        step = self.exhaust("threads", limit=3)
        self.assertEqual(step["next_action"], "reconcile")
        self.assertEqual(self.complete()["outcome"], "partial")
        self.assertFalse(self.review.start(1)["claimed"])
        self.assertEqual(self.review.state.checkpoint(1)["series_base"], self.item["version"])
        thread["notes"].append(note(301, 2, body="Does this explain the guard?"))
        self.assertEqual(self.start()["interruptions"], {})
        self.issue()
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "findings")

    def test_new_reply_resets_only_its_own_standalone_budget(self):
        self.record("code")
        self.record("tests")
        self.issue()
        self.record("series")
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
            self.review.interrupt(1, self.token, "threads")
            self.review.release(1, self.token)
        snap = self.start()
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], ["b"])
        self.assertEqual(snap["interruptions"], {"threads": 1})
        self.issue()
        self.record_threads()
        self.assertEqual(self.complete()["outcome"], "partial")

    def test_threads_share_the_first_batch_on_a_push_before_the_gate(self):
        self.request(self.access["code"], "add", finding=OBSERVATION)
        self.confirm()
        self.publish_batch()
        self.review.release(1, self.token)
        self.item["version"] = version(21, head="fix")
        self.start()
        self.review.review_passes(1, self.token, scope="kernel")
        self.assertCountEqual(self.issue(), ["code", "tests", "kernel", "threads"])
        self.record("code")
        self.review.interrupt(1, self.token, "kernel")
        self.review.interrupt(1, self.token, "threads")
        self.record("tests")
        self.assertEqual(list(self.issue()), ["series"])
        self.record("series")
        self.review.release(1, self.token)
        snap = self.start()
        self.assertEqual(snap["ready_roles"], ["threads"])
        self.assertEqual(snap["first_rounds"], 1)
