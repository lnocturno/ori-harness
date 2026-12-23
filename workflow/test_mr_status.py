"""Personal status must not take work, mark reviews complete or lose human feedback."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import mr_journal
import mr_status
import mr_table
import ori_cli
import project_registry
from fixture_projects import fixture
from mr_contract import digest
from mr_messages import signature
from mr_review import Monitor
from mr_threads import completion_marker
from project_registry import LocalProject
from test_mr_github import MESSAGES, VIEWER, Fixture
from test_mr_snapshot import GitLabFixture


def thread(tid, author, body, state="open"):
    return dict(id=str(tid), status=state,
                notes=[dict(id=tid, author=dict(id=author), body=body)])


class PersonalStatusTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home)))
        self.entry = LocalProject(self.home, monitor=True, maintainer=True)
        self.api = GitLabFixture()
        self.item = self.api.snapshot(1, ci=False)
        self.version = self.item["version"]
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.monitor = Monitor(self.api, self.db, MESSAGES)
        self.key = self.api.scope, 1, digest(self.version)

    def complete(self):
        self.monitor.save(self.item, "reviewed")
        self.db.execute("INSERT INTO followups VALUES (?, ?, ?, '{}', 42)", self.key)
        summary = thread(42, 1, completion_marker(self.version), "comment")
        self.item["discussions"].append(summary)
        return summary

    def summary(self):
        return mr_status.summarize(self.monitor, self.item, self.entry, True)

    def test_only_a_visible_completion_for_the_current_revision_passes(self):
        self.assertEqual(self.summary()["agent"]["state"], "pending")
        note = self.complete()["notes"][0]
        self.assertEqual(self.summary()["agent"]["state"], "passed")
        note["author"]["id"] = 2
        self.assertEqual(self.summary()["agent"]["state"], "recheck")
        note["author"]["id"] = 1
        note["body"] = "old summary"
        self.assertEqual(self.summary()["agent"]["state"], "recheck")
        note["body"] = completion_marker(self.version)
        self.item["version"] = dict(self.version, id="new", head="new")
        self.item["diff"]["created_at"] = "2026-01-01T00:00:00Z"
        row = self.summary()
        self.assertEqual(row["agent"]["state"], "recheck")
        self.assertEqual(row["agent"]["since"], 1767225600)
        self.assertEqual(row["reviewed_version"], self.version)
        self.assertEqual(row["rounds"], 1)

    def test_root_ownership_and_human_approval_are_independent(self):
        self.complete()
        signed = "Evidence\n\n" + signature(["model"])
        human = thread(1, 1, "Manual comment")
        human["notes"].append(thread(11, 1, signed)["notes"][0])
        self.item["discussions"].extend([
            human, thread(2, 2, signed), thread(3, 1, signed, "resolved"),
            thread(4, 2, "Unthreaded", "comment"),
        ])
        row = self.summary()
        self.assertEqual(row["human"], dict(approved=True, open=2))
        self.assertEqual(row["agent"]["state"], "passed")
        self.item["discussions"].extend([
            thread(5, 1, signed), thread(6, 1, "Reviewed with LLM Codex · `model`"),
        ])
        row = self.summary()
        self.assertEqual(row["agent"]["state"], "findings")
        self.assertEqual(row["agent"]["open"], 2)

    def test_changes_to_registered_discussions_need_follow_up(self):
        self.complete()
        self.db.execute("INSERT INTO agent_threads VALUES (?, 1, '5', 5)", (self.api.scope,))
        self.assertEqual(self.summary()["agent"]["state"], "blocked")
        discussion = thread(5, 1, "Edited root")
        self.item["discussions"].append(discussion)
        seen = self.monitor.observe(self.item)
        self.db.execute("UPDATE followups SET threads=?", (json.dumps(seen),))
        row = self.summary()
        self.assertEqual(row["agent"]["state"], "findings")
        self.assertEqual(row["agent"]["open"], 1)
        discussion["notes"].append(thread(7, 2, "Fixed?")["notes"][0])
        self.assertEqual(self.summary()["agent"]["state"], "recheck")
        self.assertEqual(self.summary()["rounds"], 1)

    def test_personal_filter_does_not_change_queue_policy_or_claim_ownership(self):
        self.item["author"]["id"] = 1
        self.assertEqual(self.summary()["agent"]["state"], "disabled")
        plan = dict(worker="one", action="full_review", started_at=100, version=self.version)
        self.db.execute("INSERT INTO claims VALUES (?, 1, 'private', 9999999999, ?)",
                        (self.api.scope, json.dumps(plan)))
        row = self.summary()
        self.assertEqual(row["agent"]["state"], "reviewing")
        self.assertEqual(row["agent"]["since"], 100)
        self.assertNotIn("private", json.dumps(row))
        self.item["version"] = dict(self.version, id="updated", head="next")
        self.assertNotEqual(self.summary()["agent"]["state"], "reviewing")
        self.item["draft"] = True
        self.assertEqual(self.summary()["agent"]["state"], "draft")

    def test_preview_discards_all_writes_and_does_not_create_locks(self):
        path = mr_journal.state_file()
        path.parent.mkdir()
        self.complete()
        self.db.commit()
        with closing(sqlite3.connect(path)) as db:
            self.db.backup(db)
        before = path.read_bytes()
        with mr_journal.preview() as db:
            monitor = Monitor(self.api, db, MESSAGES)
            self.assertEqual(monitor.reviewed_revisions(1), 1)
            self.assertIsNone(monitor.lock_dir)
            db.execute("DELETE FROM followups")
            db.commit()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_approval_decisions_on_both_forges(self):
        with patch.object(self.api, "get", return_value=dict(approved=True, approved_by=[])):
            self.assertFalse(self.api.approved(self.item))
        with patch.object(self.api, "get", return_value=dict(approved_by=[dict(user=dict(id=1))])):
            self.assertTrue(self.api.approved(self.item))
        github = Fixture()
        for state, expected in (("APPROVED", True), ("COMMENTED", True),
                                ("CHANGES_REQUESTED", False), ("APPROVED", True),
                                ("DISMISSED", False)):
            index = len(github.reviews)
            github.reviews.append(dict(id=index, node_id=str(index), commit_id="head",
                                       state=state, user=VIEWER, body="", html_url="review"))
            self.assertEqual(github.approved(github.snapshot(1, ci=False)), expected)

    def test_project_visibility_filters_before_detail_requests_and_never_fetches_ci(self):
        config = self.home / "ori-harness/config.toml"
        config.parent.mkdir()
        github = Fixture()
        self.enterContext(patch("mr_forge.GitHub", return_value=github))
        self.enterContext(patch.object(LocalProject, "checkout", return_value=self.home))
        self.enterContext(patch("mr_forge.projects.select", return_value=fixture("driver")))
        self.enterContext(patch.object(github, "commit_checks", side_effect=AssertionError))
        self.enterContext(patch.object(github, "merge_checks", side_effect=AssertionError))
        config.write_text(f'[projects.driver]\nrepository = "{self.home}"\n')
        with patch.object(github, "snapshot", side_effect=AssertionError):
            self.assertFalse(self.invoke()["projects"][0]["merge_requests"])
        config.write_text(config.read_text() + "maintainer = true\n")
        result = self.invoke("--project", "driver")
        self.assertFalse(result["projects"][0]["monitor"])
        row, = result["projects"][0]["merge_requests"]
        self.assertEqual(row["agent"]["state"], "disabled")
        self.assertFalse(row["mine"])
        self.assertFalse(self.invoke("--mine")["projects"][0]["merge_requests"])
        github.pr["user"] = VIEWER
        self.assertTrue(self.invoke("--mine")["projects"][0]["merge_requests"][0]["mine"])
        self.assertFalse(mr_journal.state_file().exists())
        self.assertFalse(github.writes)
        self.assertEqual(self.invoke("--project", "missing", code=1)["status"], "FAIL")

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ori_cli.main(["mr", "status", "--json", *args]), code)
        return json.loads(out.getvalue())

    def test_partial_failures_keep_the_request_and_other_projects(self):
        registry = project_registry.Registry(dict(app=self.entry, driver=self.entry))
        github = Fixture()
        with (patch("mr_status.project_registry.load", return_value=registry),
              patch.object(LocalProject, "checkout", return_value=self.home),
              patch("mr_forge.projects.select", return_value=fixture("driver")),
              patch("mr_forge.GitHub", return_value=github),
              patch.object(github, "snapshot", side_effect=ValueError("incomplete page"))):
            result = self.invoke(code=2)
        self.assertEqual(result["status"], "INCOMPLETE")
        driver, app = result["projects"]
        self.assertEqual([driver["name"], app["name"]], ["driver", "app"])
        self.assertIn("expected", app["errors"][0])
        self.assertIn("incomplete page", driver["errors"][0])
        self.assertEqual(driver["merge_requests"][0]["agent"]["state"], "unknown")

    def test_missing_approval_does_not_hide_thread_counts(self):
        with patch.object(self.api, "approved", side_effect=ValueError("not available")):
            item, approved, warning = mr_status.read_request(self.api, 1)
        row = mr_status.summarize(self.monitor, item, self.entry, approved)
        self.assertIn("approvals", warning)
        self.assertIsNone(row["human"]["approved"])
        self.assertEqual(row["agent"]["open"], 0)

    def test_cyclic_or_ambiguous_stacks_never_drop_rows(self):
        def row(iid, source, target):
            return dict(iid=iid, version=dict(self.version, source_repository="same",
                                             target_repository="same", source_branch=source,
                                             target_branch=target))

        rows = mr_status.stack([row(1, "a", "b"), row(2, "b", "a")])
        self.assertEqual([r["parent"] for r in rows], [None, 1])
        rows = mr_status.stack([row(1, "a", "b"), row(2, "b", "c"), row(3, "b", "d")])
        self.assertTrue(all(r["parent"] is None for r in rows))

    def test_stacks_respect_repository_identity_and_render_links_only_in_terminals(self):
        self.complete()
        row = self.summary()
        row.update(mine=True, title="Fix\ncontrol\033", web_url="https://example.org/1")
        child = dict(row, iid=2, reference="!2", mine=False,
                     version=dict(self.version, source_branch="leaf", target_branch="topic",
                                  target_repository=self.version["source_repository"]))
        fork = dict(child, iid=3, reference="!3",
                    version=dict(child["version"], target_repository="fork"))
        rows = mr_status.stack([child, row, fork])
        self.assertEqual([(r["iid"], r["parent"]) for r in rows], [(1, None), (2, 1), (3, None)])
        group = dict(name="app", maintainer=True, errors=[], merge_requests=rows, forge="gitlab")
        plain = mr_table.table([group], width=80, now=0, color=False, links=False)
        self.assertIn("!1 ★", plain)
        self.assertIn("└─!2", plain)
        self.assertNotIn("\033", plain)
        rich = mr_table.table([group], width=80, now=0, color=True, links=True)
        self.assertIn("\033]8;;https://example.org/1\033\\!1\033]8;;", rich)
        self.assertIn("\033[32m", rich)
        self.assertNotIn("control\033", rich)
