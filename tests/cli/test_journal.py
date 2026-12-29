"""Exercise the standalone issue journal with an isolated project and local Git history."""

import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ori.common.git import git
from ori.journal import database
from ori.project import registry as project_registry

ORI = Path(__file__).resolve().parents[2] / "bin/ori"
MR = "https://git.example/group/sample/-/merge_requests/8"
PR = "https://github.com/example/sample/pull/42"


class ProjectJournal(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home),
                                     XDG_STATE_HOME=str(self.home / "state"),
                                     XDG_CONFIG_HOME=str(self.home / "config"),
                                     GIT_CONFIG_NOSYSTEM="1"))
        self.repo = self.home / "sample"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "develop")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.com")
        self.base = self.commit("main.c")
        git(self.repo, "switch", "-qc", "topic")
        self.head = self.commit("topic.c")
        git(self.repo, "tag", "develop", self.head)
        project_registry.register("sample", self.repo, "develop")

    def commit(self, path):
        (self.repo / path).write_text("content")
        git(self.repo, "add", "--", path)
        git(self.repo, "commit", "-qm", "add file")
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def cli(self, *args, body="", ok=True, cwd=None):
        response = subprocess.run(
            [ORI, "journal", *args, "--json"], cwd=cwd or self.repo,
            text=True, input=body, capture_output=True,
        )
        self.assertEqual(response.returncode, 0 if ok else 1, response.stderr + response.stdout)
        data = json.loads(response.stdout)
        self.assertEqual(data["status"], "PASS" if ok else "FAIL")
        return data

    def review(self, url=MR, thread="T1", head=None, title="Missed wakeup", ok=True):
        return self.cli(
            "add", "main.c", "--title", title, "--mr", url, "--thread", thread,
            "--base", self.base, "--head", head or self.head, "--reason", "Present on develop",
            body="The waiter sleeps forever.", ok=ok,
        )

    def test_configured_journal_claims_owner_on_first_write(self):
        project_registry.state_file().unlink()
        config = project_registry.settings()[0]
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('[projects.sample]\nrepository = "~/sample"\nref = "develop"\n')
        args = ("add", "main.c", "--project", "sample", "--title", "One")
        self.cli(*args, body="A problem")
        other = self.home / "other"
        git(self.home, "clone", "-q", str(self.repo), str(other))
        git(other, "branch", "develop", self.base)
        git(other, "remote", "set-url", "origin", "git@git.example:other/sample")
        config.write_text('[projects.sample]\nrepository = "~/other"\nref = "develop"\n')
        # A separate root cannot inherit the original journal.
        git(other, "switch", "--orphan", "new")
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        (other / "main.c").touch()
        git(other, "add", ".")
        git(other, "commit", "-qm", "other")
        git(other, "branch", "-f", "develop")
        result = subprocess.run([ORI, "journal", *args, "--json"], cwd=self.repo, text=True,
                                input="A problem", capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("another repository", json.loads(result.stdout)["errors"][0])

    def test_manual_lifecycle_without_an_audit(self):
        self.assertEqual(self.cli("list")["items"], [])
        self.assertFalse(database.path("sample").exists())
        args = ("add", "main.c", "--project", "sample", "--title", "Missed wakeup")
        added = self.cli(*args, body="The waiter sleeps forever.", cwd=self.home)
        self.assertEqual((added["base"], added["priority"]), (self.base, "normal"))
        self.assertTrue(added["created"])
        key = added["id"]
        retry = self.cli(*args, body="The waiter sleeps forever.\n")
        self.assertEqual(retry, dict(added, created=False))
        self.cli("assess", "O-1", "pending", "--priority", "high", "--reason", "why", ok=False)
        self.cli("assess", "O-1", "confirmed", "--priority", "high", "--reason", "common path")
        item, = self.cli("list", "--priority", "high", "--source", "manual")["items"]
        self.assertEqual(item["id"], key)
        self.cli("close", key, "--project", "other", "--reason", "wrong project", ok=False)
        self.cli("close", key, "--reason", "Integrated on develop")
        self.assertEqual(self.cli("list")["total"], 0)
        closed, = self.cli("show", "--closed", key)["items"]
        self.assertEqual(closed["reason"], "Integrated on develop")
        self.cli("reopen", key)
        self.cli("show", key, cwd=self.home, ok=False)
        item, = self.cli("show", "sample:" + key, cwd=self.home)["items"]
        self.assertEqual([n["action"] for n in item["history"]],
                         ["create", "assess", "close", "reopen"])
        self.assertNotIn("run", item)
        self.assertFalse((project_registry.state_file().parent / "audit").exists())
        with database.connect("sample") as db:
            self.assertFalse(db.execute("SELECT 1 FROM audit_passes").fetchone())

    def test_failed_first_link_leaves_an_empty_readable_store(self):
        args = ("add", "main.c", "--title", "One")
        self.cli(*args, "--finding", "F-1", body="First", ok=False)
        self.assertEqual(self.cli("list")["items"], [])
        self.assertEqual(self.cli("list", "--all")["items"], [])
        self.cli(*args, body="First")
        self.cli("close", "F-1", "--project", "", "--reason", "wrong", ok=False)
        self.assertEqual(self.cli("list", "./")["total"], 1)

    def test_fresh_evidence_and_reopening_check_every_link(self):
        self.review()
        args = ("add", "main.c", "--title", "Missed wakeup")
        for trace in ("first", "second", "second"):
            self.cli(*args, "--evidence", trace, body="The waiter sleeps forever.")
        item, = self.cli("show", "F-1")["items"]
        self.assertEqual([o.get("evidence") for o in item["observations"]],
                         [None, "first", "second"])
        self.cli(*args, "--finding", "F-1", body="Another path")
        self.cli("close", "F-1", "--reason", "fixed")
        self.cli(*args, body="Another path")
        self.cli("reopen", "F-1", ok=False)

    def test_duplicate_links_cannot_form_a_cycle(self):
        for title in ("First", "Second", "Third"):
            self.cli("add", "main.c", "--title", title, body="Details")
        for source, target in ((1, 2), (2, 3), (3, 1)):
            self.cli("assess", f"O-{source}", "duplicate", "--duplicate-of", f"O-{target}",
                     "--reason", "Same cause", ok=source != 3)
        self.assertEqual(self.cli("list", "./", "F-1")["total"], 3)

    def test_only_tracked_base_files_and_complete_review_context(self):
        for path in ("topic.c", "../main.c", "*.c", "./main.c", ""):
            with self.subTest(path=path):
                self.cli("add", path, "--title", "Incomplete", body="details", ok=False)
        self.cli("add", "main.c", "--title", "Incomplete", "--mr", MR, body="details", ok=False)
        self.review(head="bad", ok=False)
        git(self.repo, "update-ref", "refs/heads/develop", self.head)
        self.review(ok=False)
        self.assertFalse(database.path("sample").exists())

    def test_thread_identity_survives_rewording_new_head_and_closure(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda _: self.review(), range(2)))
        self.assertEqual(sum(r["created"] for r in attempts), 1)
        key = attempts[0]["id"]
        self.assertEqual(attempts[1]["id"], key)
        head = self.commit("later.c")
        with ThreadPoolExecutor(max_workers=2) as pool:
            retries = list(pool.map(lambda _: self.review(MR + "/", title="Reworded", head=head),
                                    range(2)))
        self.assertEqual(retries, [dict(attempts[0], created=False)] * 2)
        self.assertEqual(self.review()["id"], key)
        item, = self.cli("show", "--source", "mr")["items"]
        self.assertEqual([(n["mr"], n["head"]) for n in item["discussions"]],
                         [(MR, self.head), (MR, head)])
        self.assertEqual(item["observations"][-1]["assessments"][0]["reason"],
                         "Present on develop")
        self.cli("close", key, "--reason", "Fixed upstream")
        self.assertEqual(self.review(head=self.commit("closed.c"))["state"], "closed")
        closed, = self.cli("show", "--closed", key)["items"]
        self.assertEqual(closed["history"][:-1], item["history"])
        self.assertEqual(self.cli("list")["total"], 0)

    def test_rechecks_are_specific_to_the_thread_and_keep_the_latest_decision(self):
        key = self.review()["id"]
        self.cli("assess", "O-1", "confirmed", "--priority", "high", "--reason", "Common path")
        head = self.commit("next.c")
        self.assertEqual(self.review(PR, head=head)["id"], key)
        self.assertEqual(self.review(head=head)["priority"], "high")
        item, = self.cli("show", key)["items"]
        self.assertEqual([(n["mr"], n["head"]) for n in item["discussions"]],
                         [(MR, self.head), (PR, head), (MR, head)])
        for action in ("pending", "rejected"):
            self.cli("assess", "O-1", action, "--reason", "Needs investigation")
            self.assertEqual(self.review(head=self.commit(action))["id"], key)
            saved, = self.cli("show", "O-1")["items"]
            self.assertEqual(saved["assessments"][-1]["verdict"], action)

    def test_external_evidence_keeps_the_first_source_and_existing_decision(self):
        first = self.cli("add", "main.c", "--title", "Missed wakeup",
                         body="The waiter sleeps forever.")
        self.cli("assess", "O-1", "rejected", "--reason", "Unreachable")
        duplicate = self.review(PR)
        self.assertFalse(duplicate["created"])
        self.assertEqual(self.review(PR), duplicate)
        item, = self.cli("show", "--source", "mr")["items"]
        self.assertEqual(item["source"], "manual")
        self.assertEqual(item["observations"][0]["assessments"][-1]["verdict"], "rejected")
        self.assertEqual(item["discussions"][-1]["mr"], PR)
        self.assertNotEqual(self.review(MR, title="Different issue")["id"], first["id"])

    def test_scoped_queries_and_mutations_never_guess_a_project(self):
        args = ("add", "main.c", "--title", "Lost data")
        self.cli(*args, body="Empty input")
        other = self.home / "other"
        git(self.repo, "clone", "-q", "--branch", "develop", str(self.repo), str(other))
        project_registry.register("other", other, "develop")
        self.cli(*args, "--project", "other", body="Empty input")
        page = self.cli("search", "EMPTY", "--all", "--limit", "1")
        self.assertEqual((page["total"], page["next_page"]), (2, 2))
        self.assertEqual(page["items"][0]["id"], "other:F-1")
        second = self.cli("show", "--all", "--limit", "1", "--page", "2")
        self.assertEqual(second["items"][0]["id"], "sample:F-1")
        self.cli("show", "--all", "F-1", ok=False)
        self.cli("close", "F-1", "--reason", "ambiguous", cwd=self.home, ok=False)
        self.cli("close", "other:F-1", "--project", "sample", "--reason", "wrong", ok=False)
        self.cli("assess", "O-1", "duplicate", "--duplicate-of", "other:O-1",
                 "--reason", "wrong", ok=False)
        self.cli("close", "other:F-1", "--reason", "fixed")
        self.assertEqual(self.cli("show", "F-1")["items"][0]["project"], "sample")
        self.assertEqual(self.cli("list", cwd=other)["total"], 0)

    def test_link_differently_worded_evidence_and_reject_thread_reassignment(self):
        self.cli("add", "main.c", "--title", "One", body="Evidence")
        self.cli("add", "main.c", "--title", "Two", body="Different")
        args = ("add", "main.c", "--title", "Related", "--mr", MR, "--thread", "T1",
                "--head", self.head, "--base", self.base, "--reason", "Reproduces")
        result = self.cli(*args, "--finding", "F-2", body="At another caller")
        self.assertEqual((result["id"], result["created"]), ("F-2", False))
        self.cli(*args, "--finding", "F-1", body="Reworded", ok=False)
        item, = self.cli("show", "F-2")["items"]
        self.assertEqual([o["id"] for o in item["observations"]], ["O-2", "O-3"])
        self.assertEqual(item["title"], "Two")
        self.assertEqual(len(item["discussions"]), 1)
