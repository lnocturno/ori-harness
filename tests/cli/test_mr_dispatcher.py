"""Exercise dispatcher decisions with a private journal and local thread metadata."""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from ori.agents.codex import runs
from ori.mr import activity, inventory, state, status
from ori.mr.dispatcher import author, jobs, plan, queue, report, store, tick
from ori.mr.review import tasks
from ori.mr.review.session import Review
from ori.mr.threads import save_verdict
from ori.project.registry import LocalProject, Registry
from tests.cli.mr_database import submit
from tests.cli.test_mr_github import MESSAGES
from tests.cli.test_mr_monitor import (
    FakeGitLab,
    note,
    publish,
    register_thread,
    submit_passes,
    version,
)
from tests.fixture_projects import fixture

THREAD = "00000000-0000-0000-0000-000000000001"


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home), CODEX_THREAD_ID=THREAD,
                                     CODEX_SQLITE_HOME=str(self.home)))
        self.db = self.enterContext(store.ledger())
        self.lab = FakeGitLab()
        self.entry = self.author_entry(review="all")
        self.project = fixture("app")
        self.enterContext(patch("ori.project.registry.load",
                                side_effect=lambda: Registry({"app": self.entry})))
        self.enterContext(patch.object(LocalProject, "checkout", return_value=self.home))
        self.enterContext(patch("ori.mr.forge.bind.open_forge",
                                return_value=(self.project, self.lab)))
        self.journal = self.enterContext(state.writer("app"))
        self.review = Review(self.lab, self.journal, MESSAGES)
        with self.journal:
            self.journal.execute("INSERT INTO initialized VALUES (?)", (self.lab.scope,))
        self.codex = self.enterContext(closing(sqlite3.connect(self.home / "state_1.sqlite")))
        self.codex.executescript("""
            CREATE TABLE threads (id, cwd, name, created_at, thread_source, agent_role,
                                  archived DEFAULT 0, is_pinned DEFAULT 0,
                                  rollout_path, agent_path);
            CREATE TABLE thread_spawn_edges (parent_thread_id, child_thread_id);
        """)

    def author_entry(self, *iids, review="off"):
        marked = frozenset((self.lab.scope, i) for i in iids or (1, 2, 3, 4, 5, 17))
        return LocalProject(self.home, review=review, autofix=True, autofix_requests=marked)

    def candidates(self):
        data = inventory.fetch(self.lab, "app", everyone=True)
        return [("app", self.entry, self.project, data)], []

    def worker(self):
        self.lab.add(1)
        return self.launch()

    def launch(self, thread=THREAD):
        launch, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        with self.codex:
            self.codex.execute("""
                INSERT INTO threads (id,cwd,name,created_at,thread_source,rollout_path)
                VALUES (?,?,?,unixepoch(),'agent_created_thread',?)
            """, (thread, str(Path.cwd()), launch["title"], str(self.home / thread)))
        return launch["id"]

    def event(self, thread, event, **info):
        payload = dict(type=event, turn_id=thread, started_at=1, completed_at=2) | info
        with (self.home / thread).open("a") as out:
            print(json.dumps(dict(type="event_msg", payload=payload)), file=out)

    def status_result(self, *, reviews=False, iid=None, data=None):
        data = data or inventory.fetch(self.lab, "app", everyone=True)
        with patch.object(inventory, "collect",
                          return_value=[("app", (self.home, self.project, data), None)]):
            result = status.status(SimpleNamespace(project="app", reviews=reviews, iid=iid,
                                                   refresh=False, watch=False, json=True))
        self.assertEqual(result["status"], "PASS", result)
        return result

    def status(self, **kwargs):
        return self.status_result(**kwargs)["projects"][0]["merge_requests"]

    def test_shared_slots_count_global_reservations_until_release(self):
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        self.lab.add(2)
        self.lab.add(3)
        self.review.start(3)
        launch = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual([(r["kind"], r["iid"]) for r in launch],
                         [("autofix", 1), ("review", 2)])
        result = self.status_result(reviews=True, iid=1)
        row, = result["projects"][0]["merge_requests"]
        self.assertEqual(row["review"]["waiting_for"], "autofix")
        self.assertEqual(result["active_workers"], 2)
        self.assertEqual(result["finished_workers"], 0)
        self.assertEqual(result["last_round"]["waiting_tasks"], 1)
        with self.db:
            jobs.finish(self.db, store.active(self.db)[1], 2, "launch_timeout")
        self.assertEqual(self.status_result(reviews=True)["active_workers"], 1)

    def test_review_status_keeps_totals_across_revisions_and_hides_chats(self):
        ident = self.worker()
        jobs.owner(self.db, ident, THREAD)
        with self.db:
            jobs.finish(self.db, store.active(self.db)[0], 1, "cyber_policy")
        before = store.path().read_bytes()
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(store.path().read_bytes(), before)
        self.assertNotIn(THREAD, json.dumps(row))
        self.assertNotIn("chat", json.dumps(row))
        self.assertEqual(row["review"]["state"], "pending")
        self.assertEqual(row["review"]["since"], row["history"][0]["ended"])
        with self.db:
            queue.reserve(self.db, store.pending(self.db)[0]["id"], 2)
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["state"], "running")
        self.assertEqual(row["review"]["attempts"], 2)
        self.assertEqual(row["review"]["failed"], 1)
        self.assertIsNone(row["review"]["last_error"])
        self.lab.items[1]["version"] = version(21, head="next")
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(row["review"]["attempts"], 2)
        self.assertEqual(row["review"]["failed"], 1)
        self.assertIsNone(row["review"]["last_error"])
        self.assertEqual(row["review"]["state"], "pending")
        self.assertEqual(len(row["history"]), 2)
        self.assertEqual(row["head_changes"], dict(total=0, without_completion=0))

    def test_head_changes_fold_retries_and_exclude_the_current_head(self):
        history = [dict(head=head, result=result) for head, result in (
            ("a", "interrupted"), ("a", "completed"), ("a", "interrupted"),
            ("b", "interrupted"), ("b", "interrupted"), ("a", "running"),
        )]
        self.assertEqual(activity.head_changes(history), dict(total=2, without_completion=1))

    def test_personal_status_tracks_published_parent_and_waiting_child_separately(self):
        self.entry = self.author_entry()
        parent = self.lab.add(1, author=dict(id=1), target_tip="new")
        child = self.lab.add(2, author=dict(id=1), target_tip="b",
                             version=dict(version(21, base="b", head="c", target="topic"),
                                          source_branch="leaf"))
        for item in (parent, child):
            self.review.state.save(item, "reviewed")
        self.journal.commit()
        observed = self.candidates()
        entry, = tick.schedule(self.db, observed, self.codex)["launch"]
        group = plan.evaluate(*observed)[1][0][1]
        with self.db:
            self.db.execute("UPDATE attempts SET thread=?, started=unixepoch()", (THREAD,))
            self.db.executemany("INSERT INTO author_work(job,iid,pin) VALUES (?,?,?)",
                                [(entry["id"], r["iid"], json.dumps(dict(r, fix_snapshot="pin")))
                                 for r in group])
        root, leaf = self.status()
        self.assertEqual(root["autofix"]["state"], "running")
        self.assertEqual((root["action"], leaf["action"]), (None, None))
        self.assertEqual(leaf["autofix"]["state"], "waiting")
        self.assertEqual(leaf["autofix"]["parent"], 1)
        self.assertEqual(leaf["autofix"]["since"], store.active(self.db)[0]["created"])
        with self.db:
            author.record(self.db, entry["id"], 1, "published", "updated")
        parent["version"] = version(22, head="updated")
        root, leaf = self.status()
        self.assertEqual(root["autofix"]["state"], "published")
        self.assertEqual(root["autofix"]["chat_url"], f"codex://threads/{THREAD}")
        self.assertIsNone(root["chat_url"])
        self.assertEqual(leaf["autofix"]["state"], "running")
        with self.db:
            author.record(self.db, entry["id"], 2, "prepared", "local", "needs approval")
        detail, = self.status(iid=2)
        self.assertEqual(detail["parent"], 1)
        self.assertEqual(detail["action"], "inspect")
        self.assertEqual(detail["history"][0]["sha"], "local")
        self.assertEqual(detail["history"][0]["reason"], "needs approval")

    def test_running_child_follows_its_own_published_parent_across_a_base_change(self):
        ident = self.autofix()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        waiting, = self.status(iid=2)
        self.assertEqual(waiting["rebase"], dict(state="inherited", ancestor=1))
        self.assertEqual(waiting["autofix"]["waiting_for"], "!1")
        with self.db:
            author.record(self.db, ident, 1, "published", "updated")
        self.lab.items[1]["version"] = version(22, base="new", head="updated")
        child = self.lab.items[2]
        child.update(target_tip="updated", version=dict(child["version"], id=23, base="old"))
        row, = self.status(iid=2)
        fix = row["autofix"]
        parent, = self.status(iid=1)
        self.assertEqual(row["rebase"]["state"], "direct")
        self.assertEqual((fix["state"], fix["attempts"], fix["parent"]), ("running", 1, 1))
        self.assertEqual(fix["since"], parent["autofix"]["since"])
        self.assertEqual(fix["chat_url"], f"codex://threads/{THREAD}")
        self.assertEqual(row["history"][0]["version"], 21)
        self.assertIsNone(row["action"])

        self.event(THREAD, "task_started")
        self.event(THREAD, "turn_aborted")
        row, = self.status(iid=2)
        stopped = row["autofix"]
        self.assertEqual((stopped["waiting_for"], stopped["attempts"]), ("dispatcher", 1))
        self.assertEqual(stopped["last_error"], "turn_aborted")
        self.assertEqual(stopped["chat_url"], fix["chat_url"])

        for change in (dict(head="external"), dict(target_branch="another")):
            with self.subTest(change=change), patch.dict(child["version"], change):
                row, = self.status(iid=2)
                self.assertIsNone(row["autofix"]["chat_url"])
        child["target_tip"] = "external"
        row, = self.status(iid=2)
        self.assertIsNone(row["autofix"]["chat_url"])

    def test_preview_caps_and_duplicate_polls(self):
        for iid in range(15):
            self.lab.add(iid + 1)
        observed = self.candidates()
        preview = tick.schedule(self.db, observed)
        self.assertEqual(len(preview["launch"]), 10)
        self.assertFalse(store.active(self.db))
        with patch("ori.project.registry.settings", return_value=(
            self.home, {"dispatcher": {"max_workers": 2}}
        )):
            self.assertEqual(len(tick.schedule(self.db, observed, self.codex)["launch"]), 2)
            with store.ledger() as second:
                self.assertEqual(tick.schedule(second, observed, self.codex)["launch"], [])
        self.assertEqual(len(tick.schedule(self.db, observed, self.codex)["launch"]), 8)

    def test_rebase_before_review_and_whole_tree_exclusion(self):
        for iid, branch, target in ((1, "parent", "main"), (2, "child", "parent")):
            pin = version(iid, base="old", head=branch, target=target)
            pin["source_branch"] = branch
            self.lab.add(iid, version=pin, target_tip=target, author={"id": 1})
        self.assertEqual(plan.evaluate(*self.candidates())[1][0][0].members, (1, 2))
        result = self.review.start(2)
        self.lab.add(3)
        observed = self.candidates()
        self.assertEqual(plan.evaluate(*observed)[1][0][0].members, (1, 2))
        preview = tick.schedule(self.db, observed)
        self.assertEqual([j["iid"] for j in preview["launch"]], [3])
        self.review.release(2, result["token"])
        launch = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual([(j["kind"], j["iid"]) for j in launch],
                         [("autofix", 1), ("review", 3)])
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])

    def test_retargeted_parent_and_child_are_pinned_before_older_reviews(self):
        self.lab.add(3)
        parent = self.lab.add(1, author=dict(id=1), target_tip="a")
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="leaf"))
        with self.db:
            for job in plan.evaluate(*self.candidates())[0]:
                queue.observe(self.db, job, 0)
        parent.update(version=version(22, target="main"), target_tip="new")
        with patch.object(queue, "limits", return_value=dict(total=1)):
            ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            root, leaf = jobs.start(self.db, ident)["requests"]
        self.assertEqual(root["rebase"]["state"], "direct")
        self.assertEqual(leaf["rebase"], dict(state="inherited", ancestor=1))
        self.assertEqual(leaf["parent"], root["iid"])
        self.assertEqual([r["iid"] for r in author.outcomes(self.db, ident)], [1, 2])
        with self.db:
            author.record(self.db, ident, 1, "published", "updated")
        self.assertEqual(author.target(self.db, ident, leaf), "updated")
        other, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual((other["kind"], other["iid"]), ("review", 3))

    def test_failed_checks_hold_reviews_across_capacity_and_retry_boundaries(self):
        self.lab.add(1, author=dict(id=1), target_tip="a",
                     ci=dict(commit="b", current=True, state="failed", url="ci"))
        self.lab.add(2, author=dict(id=1), target_tip="a",
                     version=dict(version(22), source_branch="other"),
                     synthetic_ci=dict(commit="merge", current=False, state="failed", url="merge"))
        self.lab.add(3)
        with patch.object(queue, "limits", return_value=dict(total=1)):
            first = tick.schedule(self.db, self.candidates(), self.codex)
            self.assertEqual([(r["kind"], r["iid"]) for r in first["launch"]],
                             [("autofix", 1)])
            row, = self.status(iid=2)
            self.assertEqual((row["autofix"]["state"], row["action"]), ("pending", None))
            for iid in (1, 2):
                personal, = self.status(iid=iid)
                review, = self.status(iid=iid, reviews=True)
                for item in (personal, review):
                    agent = item["review"]
                    self.assertEqual((agent["state"], agent["waiting_for"]), ("waiting", "autofix"))
                self.assertIsNone(personal["action"])
                self.assertEqual(personal["autofix"]["state"], "running" if iid == 1 else "pending")
            with self.db:
                jobs.finish(self.db, store.active(self.db)[0], first["round"] + 1, "launch_timeout")
            second, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
            self.assertEqual((second["kind"], second["iid"]), ("autofix", 2))
            self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])

    def test_wait_clock_tracks_blocking_rounds_independently_of_queue_age(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="behind")
        now = int(time.time())
        self.db.create_function("unixepoch", 0, lambda: now)
        with patch.object(queue, "limits", return_value=dict(total=0)):
            tick.schedule(self.db, self.candidates())
            row, = self.status()
            self.assertEqual(row["review"]["waiting_for"], "autofix")
            self.assertIsNone(row["review"]["since"])
            tick.schedule(self.db, self.candidates(), self.codex)
            first = now
            now += 60
            tick.schedule(self.db, ([], ["offline"]), self.codex)
            tick.schedule(self.db, self.candidates(), self.codex)
            for reviews in (True, False):
                row, = self.status(reviews=reviews)
                self.assertEqual(row["review"]["since"], first)

            item["target_tip"] = "a"
            tick.schedule(self.db, self.candidates(), self.codex)
            row, = self.status()
            self.assertEqual(row["review"]["state"], "pending")
            item["target_tip"] = "behind"
            now += 60
            tick.schedule(self.db, self.candidates(), self.codex)
            row, = self.status()
            self.assertEqual(row["review"]["since"], now)
            item["version"] = version(21, head="next")
            row, = self.status()
            self.assertIsNone(row["review"]["since"])

    def test_author_reservation_starts_a_review_wait_in_the_same_round(self):
        self.entry = self.author_entry()
        self.lab.add(1, author=dict(id=1), target_tip="a",
                     discussions=[dict(id="open", status="open", notes=[note(41, 1)])])
        register_thread(self.review, 1, "open", 41)
        with patch.object(queue, "limits", return_value=dict(total=0)):
            tick.schedule(self.db, self.candidates(), self.codex)
        self.entry = self.author_entry(review="all")
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual([j["kind"] for j in result["launch"]], ["autofix"])
        since = self.db.execute("SELECT created FROM rounds WHERE id=?",
                                (result["round"],)).fetchone()[0]
        before = store.path().read_bytes()
        for reviews in (True, False):
            row, = self.status(reviews=reviews)
            self.assertEqual(row["review"]["waiting_for"], "autofix")
            self.assertEqual(row["review"]["since"], since)
        self.assertEqual(store.path().read_bytes(), before)

    def test_completed_autofix_releases_reviews_for_unchanged_inputs(self):
        self.lab.add(1, author=dict(id=1), target_tip="a",
                     ci=dict(commit="b", current=True, state="failed", url="ci"))
        ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        with self.db:
            author.record(self.db, ident, 1, "no_changes", reason="infrastructure failure")
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        review, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual((review["kind"], review["iid"]), ("review", 1))

    def test_push_supersedes_stale_checks_and_review_in_both_views(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="a",
                            ci=dict(commit="b", current=True, state="failed", url="ci"))
        ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        old = inventory.fetch(self.lab, "app", everyone=True)
        old["observed_at"] -= 60
        with self.db:
            author.record(self.db, ident, 1, "published", "updated")
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        personal, = self.status(data=old)
        monitored, = self.status(data=old, reviews=True)
        self.assertEqual(personal["review"], monitored["review"])
        self.assertEqual(monitored["published_head"], "updated")
        self.assertNotIn("autofix", monitored)
        self.assertNotIn(THREAD, json.dumps(monitored))
        review = personal["review"]
        self.assertEqual((review["state"], review["waiting_for"]), ("waiting", "sync"))
        self.assertIsNone(review["last_error"])
        self.assertIsNone(review["open"])
        self.assertFalse(review["roles"])
        self.assertEqual(personal["autofix"]["state"], "published")
        self.assertIsNotNone(review["since"])
        self.assertEqual(review["since"], personal["autofix"]["since"])
        self.assertIsNone(personal["approval"]["approved"])
        self.assertIsNone(personal["ci"])
        self.assertEqual(personal["rebase"]["state"], "unknown")
        self.assertIsNone(personal["action"])

        item.update(version=version(21, head="updated"), ci=None)
        refreshed, = self.status()
        self.assertIsNone(refreshed["published_head"])
        self.assertEqual(refreshed["review"]["state"], "pending")
        self.assertEqual(refreshed["autofix"]["state"], "published")
        # A later observation may legitimately return to the original commit.
        old["observed_at"] = personal["autofix"]["since"] + 1
        restored, = self.status(data=old)
        self.assertIsNone(restored["published_head"])
        self.assertEqual(restored["ci"]["state"], "failed")

    def test_running_clock_spans_launch_and_changes_of_step(self):
        ident = self.worker()
        starting, = self.status(reviews=True)
        self.assertEqual(starting["review"]["state"], "running")
        self.assertEqual(starting["review"]["step"], "start")
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        tasks.prepare(self.review, 1, token, self.project, {})
        later = starting["review"]["since"] + 90
        with patch("ori.mr.review.session.time.time", return_value=later):
            for role, files in (("tests", []), ("code", ["f"])):
                submit(self.review, 1, token, role=role, agent=role, ids=[],
                       coverage={"reviewed": files})
        active, = self.status(reviews=True)
        self.assertEqual(active["review"]["step"], "reconcile")
        self.assertEqual(active["review"]["since"], starting["review"]["since"])

    def test_published_revision_waits_for_review_before_the_next_poll(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="new")
        with self.journal:
            self.review.state.save(item, "reviewed")
        item["version"] = version(21, target="main")
        register_thread(self.review, 1, "finding", 41)
        item["discussions"].append(dict(id="finding", status="open", notes=[note(41, 1)]))
        ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        self.event(THREAD, "task_started")
        with self.db:
            author.record(self.db, ident, 1, "published", "updated")
        item["version"] = version(22, base="new", head="updated", target="main")

        before = store.path().read_bytes()
        row, = self.status()
        self.assertEqual((row["review"]["waiting_for"], row["autofix"]["state"], row["action"]),
                         ("autofix", "published", None))
        self.event(THREAD, "task_complete")
        row, = self.status(iid=1)
        review, = self.status(reviews=True)
        for agent in (row["review"], review["review"]):
            self.assertEqual((agent["state"], agent["step"]), ("pending", "full"))
        self.assertEqual((row["autofix"]["state"], row["action"]), ("published", None))
        self.assertEqual(row["history"][0]["sha"], "updated")
        self.assertEqual(store.path().read_bytes(), before)
        launch, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual((launch["kind"], launch["head"]), ("review", "updated"))
        row, = self.status()
        self.assertEqual(row["autofix"]["state"], "published")
        self.assertIsNone(row["autofix"]["waiting_for"])

    def test_interrupted_review_does_not_reassign_a_published_conversation(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        register_thread(self.review, 1, "first", 41)
        finding = dict(id="first", status="open", notes=[note(41, 1)])
        item["discussions"].append(finding)
        ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        with self.db:
            author.record(self.db, ident, 1, "published", "updated")
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        with self.db:
            jobs.reconcile(self.db, self.codex, 2)
        item["version"] = version(21, head="updated")
        finding["outdated"] = True
        token = self.review.start(1)["token"]
        self.review.release(1, token)
        preview = tick.schedule(self.db, self.candidates())
        self.assertEqual([j["kind"] for j in preview["launch"]], ["review"])
        self.assertFalse(preview["pending"])

        def assigned():
            _, groups, _, errors = plan.evaluate(*self.candidates(), ledger=self.db)
            self.assertFalse(errors)
            return [row["threads"] for _, group in groups for row in group]

        self.assertEqual(assigned(), [])
        pin, = self.db.execute("SELECT pin FROM author_work WHERE job=?", (ident,)).fetchone()
        feedback = json.loads(pin)["feedback"]
        self.assertFalse(plan.handled_threads(self.db, "lib", self.lab.scope, item, feedback))
        item["ci"] = dict(commit="updated", current=True, state="failed", url="ci")
        self.assertEqual(assigned(), [[]])
        item["ci"] = None
        item["target_tip"] = "newer"
        self.assertEqual(assigned(), [[]])
        item["target_tip"] = "a"
        register_thread(self.review, 1, "second", 42)
        item["discussions"].append(dict(id="second", status="open", notes=[note(42, 1)]))
        self.assertEqual(assigned(), [["second"]])
        finding["notes"][0]["body"] = "new evidence"
        self.assertEqual(assigned(), [["first", "second"]])
        finding["notes"][0]["body"] = "comment"
        item["discussions"].pop()
        with self.journal:
            self.journal.execute("UPDATE thread_reviews SET verdict=? WHERE discussion='first'",
                                 (json.dumps(dict(status="partial", remaining="still fails",
                                                  checked_head="updated")),))
        self.assertEqual(assigned(), [["first"]])
        batch = tick.schedule(self.db, self.candidates(), self.codex)
        # The older review retains priority. The confirmed issue now queues a fix.
        self.assertEqual([j["kind"] for j in batch["launch"]], ["review"])
        self.assertEqual([j["kind"] for j in batch["pending"]], ["autofix"])

    def test_shared_pool_accepts_more_than_three_authors_and_caps_the_combined_batch(self):
        for iid in range(1, 6):
            self.lab.add(iid, author=dict(id=1), target_tip="behind",
                         version=dict(version(iid), source_branch=f"topic-{iid}"))
        for iid in range(6, 12):
            self.lab.add(iid)
        batch = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual([j["kind"] for j in batch["launch"]], ["autofix"] * 5 + ["review"] * 5)
        self.assertEqual(self.status_result(reviews=True)["active_workers"], 10)
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])

    def test_busy_member_does_not_reserve_an_unscheduled_feedback_stack(self):
        self.lab.add(1, author=dict(id=1), target_tip="a",
                     discussions=[dict(id="open", status="open", notes=[note(41, 1)])])
        register_thread(self.review, 1, "open", 41)
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="leaf"))
        self.review.start(1)
        batch = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual([(j["kind"], j["iid"]) for j in batch["launch"]], [("review", 2)])
        self.assertEqual([j["kind"] for j in batch["pending"]], ["autofix"])

    def test_autofix_waits_for_a_fresh_verdict_after_publishing_a_clean_rebase(self):
        self.entry = self.author_entry()
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        register_thread(self.review, 1, "first", 41)
        item["discussions"].append(dict(id="first", status="open", notes=[note(41, 1)]))
        seen = self.review.show(1)["discussions"][0]["seen_at"]
        verdict = dict(status="unchanged", evidence="trace", remaining="lag")
        with self.journal:
            self.review.state.save(item, "reviewed")
            save_verdict(self.review.state, 1, "first", seen, verdict, item["version"]["head"])
        ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        with self.db:
            author.record(self.db, ident, 1, "published", "rebased")
            jobs.finish(self.db, store.active(self.db)[0], 1, "idle")
        item["version"] = version(21, base="next", head="rebased")
        item["target_tip"] = "next"
        with patch("ori.mr.review.revision.equivalent", return_value=True):
            current = self.review.show(1)["discussions"][0]
            self.assertEqual(current["verdict"], verdict)
            self.assertEqual(current["seen_at"], seen)
            self.assertFalse(tick.schedule(self.db, self.candidates())["launch"])
            with self.journal:
                save_verdict(self.review.state, 1, "first", seen, verdict, "rebased")
            launch, = tick.schedule(self.db, self.candidates())["launch"]
        self.assertEqual(launch["kind"], "autofix")

    def test_autofix_revalidates_the_reserved_patch_after_an_amend(self):
        self.entry = self.author_entry()
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        register_thread(self.review, 1, "first", 41)
        item["discussions"].append(dict(id="first", status="open", notes=[note(41, 1)]))
        with self.journal:
            self.review.state.save(item, "reviewed")
        item["version"] = version(21, head="amended")
        with patch("ori.mr.review.revision.equivalent", return_value=True), patch.object(
                author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            ident = self.launch()
            jobs.start(self.db, ident)
        pin, = self.db.execute("SELECT pin FROM author_work WHERE job=?", (ident,)).fetchone()
        self.assertIn("first", json.loads(pin)["feedback"])

    def test_new_feedback_on_the_same_revision_reopens_author_work_before_poll(self):
        self.entry = self.author_entry()
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        register_thread(self.review, 1, "first", 41)
        item["discussions"].append(dict(id="first", status="open", notes=[note(41, 1)]))
        ident = self.launch()
        with patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout="")):
            jobs.start(self.db, ident)
        with self.db:
            author.record(self.db, ident, 1, "no_changes", reason="already covered")
            jobs.finish(self.db, store.active(self.db)[0], 1, "idle")
        self.assertFalse(tick.schedule(self.db, self.candidates())["launch"])
        row, = self.status()
        self.assertEqual(row["action"], "inspect")

        item["discussions"][0]["status"] = "resolved"
        register_thread(self.review, 1, "second", 42)
        item["discussions"].append(dict(id="second", status="open", notes=[note(42, 1)]))
        before = store.path().read_bytes()
        row, = self.status(iid=1)
        self.assertEqual(store.path().read_bytes(), before)
        self.assertNotIn("next", row)
        self.assertEqual((row["action"], row["autofix"]["state"]), (None, "pending"))
        self.assertIsNone(row["autofix"]["chat_url"])
        self.assertEqual(row["history"][0]["result"], "no_changes")
        with patch.object(queue, "limits", return_value=dict(total=0)):
            self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])
        row, = self.status()
        self.assertIsNone(row["action"])
        self.assertIsNone(row["autofix"]["chat_url"])
        self.assertIsNotNone(row["autofix"]["since"])
        job, = tick.schedule(self.db, self.candidates())["launch"]
        self.assertEqual(job["kind"], "autofix")

    def test_changed_revision_waits_for_review_until_rebase_takes_precedence(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        with self.journal:
            self.review.state.save(item, "reviewed")
        item["version"] = version(21, head="updated")
        register_thread(self.review, 1, "finding", 41)
        item["discussions"].append(dict(id="finding", status="open", notes=[note(41, 1)]))
        cases = (("a", "review", "autofix"), ("behind", "autofix", "review"))
        for tip, kind, dependent in cases:
            item["target_tip"] = tip
            row, = self.status()
            self.assertIsNone(row["action"])
            self.assertEqual(row[dependent]["waiting_for"], kind)
            job, = tick.schedule(self.db, self.candidates())["launch"]
            self.assertEqual(job["kind"], kind)

    def test_start_rechecks_revision_and_owner(self):
        ident = self.worker()
        with self.assertRaises(ValueError):
            jobs.owner(self.db, ident, THREAD[:-1] + "2")
        jobs.owner(self.db, ident, THREAD)
        self.lab.items[1]["version"] = version(21)
        self.assertEqual(jobs.start(self.db, ident)["reason"], "revision changed")
        self.assertIsNone(self.review.state.current_claim(1))
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])
        with self.assertRaises(ValueError):
            jobs.start(self.db, ident)

    def autofix(self):
        self.entry = self.author_entry()
        parent = self.lab.add(1, author=dict(id=1), target_tip="new")
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="leaf"))
        self.lab.add(3, author=dict(id=1), target_tip="a",
                     version=dict(version(22), source_branch="unrelated"))
        self.review.state.save(parent, "reviewed")
        self.journal.commit()
        return self.launch()

    def test_stale_manual_project_needs_a_refresh_before_review(self):
        self.entry = LocalProject(self.home)
        self.lab.add(1, author=dict(id=1), target_tip="a")
        data = inventory.fetch(self.lab, "app", everyone=False)
        data["updated_at"] -= 120
        result = self.status_result(data=data)
        self.assertTrue(result["projects"][0]["refresh_required"])
        self.assertEqual(result["projects"][0]["merge_requests"][0]["action"], "refresh")
        self.entry = LocalProject(self.home, autofix=True)
        row, = self.status(data=data)
        self.assertEqual(row["action"], "refresh")
        row, = self.status()
        self.assertEqual(row["action"], "review")
        self.entry = self.author_entry(1)
        row, = self.status(data=data)
        self.assertEqual(row["action"], "review")

    def test_disabled_projects_are_not_fetched_or_assigned(self):
        self.entry = LocalProject(self.home)
        with patch.object(inventory, "collect", return_value=[]) as collect:
            self.assertEqual(plan.observe(), ([], []))
            self.assertEqual(collect.call_args.args[0], {})
        self.entry = LocalProject(self.home, review="all")
        self.lab.add(1, author=dict(id=1), target_tip="new")
        with patch.object(plan, "autofixes", side_effect=AssertionError):
            reviews, fixes, _, errors = plan.evaluate(*self.candidates())
        self.assertEqual([job.iid for job in reviews], [1])
        self.assertEqual((fixes, errors), ([], []))

    def test_unmarked_work_never_preempts_review_or_inherits_an_edit(self):
        self.entry = LocalProject(self.home, review="all", autofix=True)
        self.lab.add(1, author=dict(id=1), target_tip="new")
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="leaf"),
                     ci=dict(commit="c", current=True, state="failed", url="ci"))
        first = tick.schedule(self.db, self.candidates())
        self.assertEqual([j["kind"] for j in first["launch"]], ["review", "review"])
        self.entry = self.author_entry(1, review="all")
        second = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual([(j["kind"], j["iid"]) for j in second["launch"]],
                         [("autofix", 1), ("review", 2)])
        child, = self.status(iid=2)
        self.assertFalse(child["autofix"]["selected"])
        self.assertIsNone(child["autofix"]["state"])
        self.assertEqual(child["review"]["state"], "running")

    def test_unmarked_parent_does_not_promote_a_feedback_fix_ahead_of_review(self):
        self.entry = self.author_entry(2, review="all")
        self.lab.add(1, author=dict(id=1), target_tip="new")
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="leaf"),
                     discussions=[dict(id="open", status="open", notes=[note(41, 1)])])
        register_thread(self.review, 2, "open", 41)
        job, group = plan.evaluate(*self.candidates())[1][0]
        self.assertFalse(job.before_review)
        self.assertEqual([r["actionable"] for r in group], [False, True])
        self.assertEqual(job.remote_targets(), {(self.lab.scope, 2)})

    def test_idle_selection_remains_visible_during_a_project_pause(self):
        self.lab.add(1, author=dict(id=1), target_tip="a")
        for enabled in (True, False, True):
            self.entry = replace(self.entry, autofix=enabled)
            row, = self.status()
            self.assertTrue(row["autofix"]["selected"])
            self.assertEqual(row["autofix"]["enabled"], enabled)
            self.assertIsNone(row["autofix"]["state"])

    def test_revoking_one_member_invalidates_a_reserved_stack(self):
        ident = self.autofix()
        self.entry = self.author_entry(1)
        self.assertFalse(jobs.start(self.db, ident)["claimed"])
        self.assertFalse(self.db.execute("SELECT * FROM author_work").fetchall())

    def test_revoking_autofix_prevents_a_queued_author_from_starting(self):
        ident = self.autofix()
        self.entry = LocalProject(self.home, review="all")
        with patch.object(author, "start", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "autofix disabled"):
                jobs.start(self.db, ident)

    def test_autofix_reads_only_its_tree_and_reuses_the_live_discussions(self):
        ident = self.autofix()
        unrelated = state.database.path("other")
        unrelated.parent.mkdir(parents=True)
        unrelated.write_bytes(b"damaged")
        del self.lab.items[3]
        with (patch.object(self.lab, "list_open", side_effect=AssertionError),
              patch.object(self.lab, "discussions", wraps=self.lab.discussions) as reads,
              patch.object(author, "git", return_value=SimpleNamespace(returncode=1, stdout=""))):
            root, leaf = jobs.start(self.db, ident)["requests"]
        self.assertEqual(reads.call_args_list, [call(1), call(2)])
        self.assertTrue(root["fix_snapshot"])
        self.assertNotIn("feedback", root)
        self.assertEqual(author.current(self.db, "app", self.lab.scope, 1),
                         (ident, dict(root, feedback={})))
        self.assertEqual((leaf["iid"], leaf["parent"]), (2, 1))
        self.assertTrue(leaf["actionable"])
        self.assertTrue(leaf["fix_snapshot"])

    def test_dependency_movement_invalidates_the_whole_assignment(self):
        ident = self.autofix()
        self.lab.items[2]["version"].update(id=23, head="changed")
        result = jobs.start(self.db, ident)
        self.assertFalse(result["claimed"])
        self.assertEqual(result["reason"], "stack changed")
        self.assertFalse(self.db.execute("SELECT * FROM author_work").fetchall())

    def test_new_failed_check_invalidates_autofix_even_on_the_same_head(self):
        ident = self.autofix()
        self.lab.items[1]["ci"] = dict(commit="b", state="failed", current=True, url="ci")
        self.assertFalse(jobs.start(self.db, ident)["claimed"])
        self.assertFalse(author.outcomes(self.db, ident))

    def test_new_finding_requires_a_new_author_assignment(self):
        ident = self.autofix()
        register_thread(self.review, 1, "new", 41)
        self.lab.items[1]["discussions"].append(dict(id="new", status="open", notes=[note(41, 1)]))
        self.assertFalse(jobs.start(self.db, ident)["claimed"])
        self.assertFalse(author.outcomes(self.db, ident))

    def test_stopped_autofix_preserves_recorded_members_until_reconciliation(self):
        ident = self.autofix()
        jobs.start(self.db, ident)
        with self.db:
            author.record(self.db, ident, 1, "published", "updated")
        self.event(THREAD, "task_started")
        self.event(THREAD, "turn_aborted")
        parent, = self.status(iid=1)
        child, = self.status(iid=2)
        self.assertEqual(parent["autofix"]["state"], "published")
        self.assertEqual(child["autofix"]["waiting_for"], "dispatcher")
        self.assertEqual(child["autofix"]["last_error"], "turn_aborted")
        self.assertIsNone(child["history"][0]["reconciled"])
        self.assertEqual(len(store.active(self.db)), 1)

    def test_silent_autofix_stop_keeps_its_time_across_reconciliation(self):
        ident = self.autofix()
        jobs.start(self.db, ident)
        self.event(THREAD, "task_started")
        self.event(THREAD, "turn_aborted", completed_at=120)
        before, = self.status(iid=1)
        self.assertEqual(before["autofix"]["since"], 120)
        self.assertEqual(before["history"][0]["ended"], 120)
        tick.schedule(self.db, self.candidates(), self.codex)
        after, = self.status(iid=1)
        self.assertEqual(after["autofix"]["state"], "pending")
        self.assertEqual(after["autofix"]["since"], 120)
        self.assertEqual(after["history"][0]["ended"], 120)
        self.assertGreater(after["history"][0]["reconciled"], 120)

    def test_autofix_timeout_keeps_the_reason_and_waits_for_the_next_round(self):
        ident = self.autofix()
        with (patch.object(self.lab, "discussions", side_effect=TimeoutError("private")),
              self.assertRaises(TimeoutError)):
            jobs.start(self.db, ident)
        self.assertFalse(author.outcomes(self.db, ident))
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(result["pending"][0]["reason"], "start_timeout")
        row, = self.status(iid=1)
        self.assertEqual(row["autofix"]["state"], "pending")
        self.assertEqual(row["autofix"]["last_error"], "start_timeout")
        self.assertEqual(row["rebase"]["state"], "direct")
        self.assertIsNone(row["action"])
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[autofix]\nmodel = "next"\neffort = "high"\n')
        retry, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual((retry["kind"], retry["number"]), ("autofix", 2))
        self.assertEqual(retry["profile"], dict(executor="native", model="gpt-6.3-astra",
                                                effort="xhigh"))
        with self.db:
            self.db.execute("UPDATE attempts SET created=0 WHERE ended IS NULL")
        self.lab.items[1]["target_tip"] = "newer"
        tick.schedule(self.db, self.candidates(), self.codex)
        changed, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual(changed["profile"], dict(executor="native", model="next", effort="high"))

    def test_child_policy_error_releases_claim_and_retries_in_the_same_round(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="kernel")
        jobs.owner(self.db, ident, THREAD)
        with self.assertRaises(ValueError):
            jobs.report(self.db, ident, "stopped by cyber_policy")
        jobs.report(self.db, ident, "interrupted", "no report")
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        with self.codex:
            self.codex.execute("INSERT INTO thread_spawn_edges VALUES (?, 'child')", (THREAD,))
            self.codex.execute("INSERT INTO threads (id,rollout_path,agent_path) "
                               "VALUES ('child', ?, '/root/kernel_1234567890')",
                               (str(self.home / "child"),))
        self.assertIsNone(runs.terminal(self.codex, THREAD))
        self.event("child", "task_started")
        usage = dict(input_tokens=1200, cached_input_tokens=900, output_tokens=80)
        self.event("child", "token_count", info=dict(total_token_usage=usage))
        self.event("child", "token_count", info=dict(total_token_usage=usage))
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["finished"])
        expires, saved = self.review.state.current_claim(1)
        self.assertGreater(expires, time.time())
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(row["review"]["last_error"], "interrupted")
        self.assertEqual((row["review"]["state"], row["review"]["failed"]), ("running", 0))
        self.assertTrue(row["review"]["since"])
        self.assertFalse(any(r["interrupted"] for r in row["review"]["roles"]))
        self.assertEqual([r["role"] for r in row["review"]["roles"] if r["running"]], ["kernel"])
        stopped = saved["passes"]["planned_at"]
        self.event("child", "task_complete", completed_at=stopped,
                   error={"codex_error_info": "cyber_policy"})
        before, = self.status(reviews=True, iid=1)
        self.assertEqual(before["review"]["last_error"], "cyber_policy")
        self.assertEqual(before["review"]["state"], "waiting")
        self.assertEqual(before["review"]["waiting_for"], "dispatcher")
        self.assertEqual(before["review"]["reason"], "interrupted")
        self.assertIsNone(before["review"]["next_action"])
        self.assertIsNone(before["review"]["started_at"])
        self.assertEqual(before["review"]["since"], stopped)
        self.assertEqual(before["history"][0]["detail"], "no report")
        self.assertIsNone(before["history"][0]["reconciled"])
        roles = before["review"]["roles"]
        self.assertEqual([r["role"] for r in roles if r["interrupted"]], ["kernel"])
        self.assertFalse(any(r["running"] for r in roles))
        self.assertEqual(self.review.state.current_claim(1), (expires, saved))
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(result["finished"][0]["reason"], "cyber_policy")
        self.assertEqual(result["finished"][0]["stopped_roles"], ["kernel"])
        self.assertEqual(result["finished"][0]["progress"]["required"], 3)
        self.assertFalse(result["pending"])
        self.assertEqual(result["archive"][0]["thread"], THREAD)
        self.assertEqual(self.review.state.current_claim(1), (0, saved))
        with patch.object(runs, "observed", side_effect=AssertionError):
            after, = self.status(reviews=True, iid=1)
        self.assertEqual(after["review"]["roles"], roles)
        self.assertEqual(after["review"]["state"], "running")
        self.assertEqual(after["review"]["step"], "start")
        self.assertIsNone(after["review"]["next_action"])
        self.assertTrue(after["history"][0]["reconciled"])
        retry, = result["launch"]
        self.assertEqual(retry["task"], result["finished"][0]["task"])
        self.assertEqual(retry["number"], 2)
        self.assertIsNone(retry["reason"])
        summary = activity.review_stats(self.db)
        self.assertEqual({k: v for k, v in summary.items() if k != "roles"},
                         dict(attempts=1, interrupted=1, blocked=1, measured=1))
        self.assertEqual(summary["roles"]["coordinator"]["blocked"], 0)
        self.assertEqual(summary["roles"]["kernel"]["blocked"], 1)
        self.assertEqual(summary["roles"]["kernel"]["input_tokens"], 1200)
        self.assertNotIn(THREAD, json.dumps(summary))
        token = self.review.start(1)["token"]
        submit(self.review, 1, token, role="kernel", agent="fresh", findings=[],
               coverage={"reviewed": ["f"]})
        row, = self.status(reviews=True)
        kernel = next(r for r in row["review"]["roles"] if r["role"] == "kernel")
        self.assertTrue(kernel["complete"])
        self.assertFalse(kernel["interrupted"])
        self.assertEqual(row["review"]["failed"], 1)

    def test_assessor_turns_are_separate_from_reviewer_coverage(self):
        result = dict(outcome="interrupted", seconds=3, input_tokens=27)
        turns = jobs.review_turns([("/root/triage_123", result),
                                   ("/root/code_456/triage_123", result)])
        self.assertEqual(turns, [dict(role="triage", **result), dict(role="other", **result)])

    def test_dispatcher_excludes_reviewers_cancelled_by_a_push(self):
        item = self.lab.add(1)
        register_thread(self.review, 1, "finding", 41)
        item["discussions"].append(dict(id="finding", status="open", notes=[note(41, 1)]))
        ident = self.launch()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        tasks.prepare(self.review, 1, token, self.project, {})
        turns = jobs.review_turns([("/root/code_123", dict(outcome="turn_aborted")),
                                   ("/root/threads_123", dict(outcome="cyber_policy"))])
        with self.db:
            self.db.execute("UPDATE attempts SET reason='revision_changed' WHERE id=?", (ident,))
            row, = store.active(self.db)
            jobs.finish(self.db, row, 1, "cyber_policy", turns=turns)
        resumed = self.review.start(1)
        self.assertEqual(resumed["file_interruptions"], 0)
        self.assertEqual(resumed["review_plan"]["budget"]["threads"], {"finding": 1})

    def test_dispatcher_recovers_a_stopped_role_without_repeating_peers(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="kernel")
        with patch("ori.mr.review.planner.time.time", return_value=time.time() - 60):
            tasks.prepare(self.review, 1, token, self.project, {})
        first = self.review.state.current_claim(1)[1]["passes"]["issued_at"]
        for role, files in (("tests", []), ("code", ["f"])):
            submit(self.review, 1, token, role=role, agent=role, ids=[],
                   coverage={"reviewed": files})
        turns = jobs.review_turns([
            (None, dict(outcome="turn_aborted")),
            ("/root/kernel_1234567890", dict(outcome="cyber_policy")),
            ("/root/code_1234567890", dict(outcome="idle")),
            ("/root/kernel_1234567890/threads", dict(outcome="interrupted")),
        ])
        with self.db:
            row, = store.active(self.db)
            jobs.finish(self.db, row, 1, "turn_aborted", turns=turns)
        row, = self.status(reviews=True)
        self.assertEqual((row["review"]["state"], row["review"]["step"]), ("pending", "full"))
        self.assertIsNone(row["review"]["next_action"])
        resumed = self.review.start(1)
        self.assertEqual(resumed["interruptions"], {"kernel": 1})
        self.assertEqual(resumed["ready_roles"], ["kernel"])
        token = resumed["token"]
        tasks.prepare(self.review, 1, token, self.project, {})
        attempt = self.review.state.current_claim(1)[1]["issued"]["kernel"]["attempt"]
        started, = self.journal.execute(
            "SELECT started FROM attempts WHERE id=?", (attempt,)).fetchone()
        self.assertGreater(int(started), first["kernel"])
        row, = self.status(reviews=True)
        roles = {r["role"]: r for r in row["review"]["roles"]}
        self.assertFalse(roles["kernel"]["interrupted"])
        self.assertEqual({role: r["issued_at"] for role, r in roles.items()},
                         dict(first, kernel=int(started)))
        submit(self.review, 1, token, role="kernel", agent="s", ids=[],
               coverage=dict(reviewed=["f"]))
        result = self.review.complete(1, 20, token, resumed["threads_at"])
        self.assertEqual(result["completeness"], "complete")
        note_body = self.lab.items[1]["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Files | ✅ Code · ✅ Tests · ✅ Kernel |", note_body)
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["state"], "complete")
        self.assertTrue(all(r["complete"] for r in row["review"]["roles"]))
        self.assertFalse(self.review.start(1)["claimed"])

    def test_coordinator_failure_does_not_fail_reviewers(self):
        token = jobs.start(self.db, self.worker())["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        self.event(THREAD, "task_started")
        self.event(THREAD, "turn_aborted")
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["last_error"], "turn_aborted")
        self.assertFalse(any(r["interrupted"] for r in row["review"]["roles"]))

    def test_stats_separate_retries_from_first_turns_and_ignore_author_work(self):
        self.worker()
        for outcome in ("cyber_policy", "idle"):
            row, = store.active(self.db)
            with self.db:
                jobs.record_runs(self.db, row["id"], jobs.review_turns([
                    (None, dict(outcome="idle", seconds=4)),
                    ("/root/kernel_1234567890", dict(outcome=outcome, seconds=3)),
                    ("/root/code_1234567890", dict(outcome="idle", seconds=2)),
                    ("/root/code2_1234567890", dict(outcome=outcome, seconds=1)),
                ]))
                jobs.finish(self.db, row, 1, outcome)
                if outcome == "cyber_policy":
                    queue.reserve(self.db, row["task"], 2)
        summary = activity.review_stats(self.db, project="app", iid=1)
        kernel = summary["roles"]["kernel"]
        self.assertEqual((kernel["runs"], kernel["blocked"], kernel["seconds"]), (2, 1, 6))
        self.assertEqual((kernel["first_runs"], kernel["first_blocked"]), (1, 1))
        code = summary["roles"]["code"]
        self.assertEqual((code["runs"], code["first_runs"], code["first_blocked"]), (4, 1, 0))
        self.assertFalse(activity.review_stats(self.db, scope=self.lab.scope, iid=2)["roles"])
        self.assertFalse(activity.review_stats(self.db, scope="another", iid=1)["roles"])
        self.db.execute("UPDATE tasks SET kind='autofix'")
        self.assertEqual(activity.review_stats(self.db)["attempts"], 0)

    def test_replaced_owner_and_pinned_chat_are_untouched(self):
        ident = self.worker()
        result = jobs.start(self.db, ident)
        self.review.release(1, result["token"])
        self.assertTrue(self.review.start(1, worker="manual")["claimed"])
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        self.codex.execute("UPDATE threads SET is_pinned=1")
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertFalse(result["finished"][0]["released"])
        self.assertFalse(result["launch"])
        self.assertFalse(result["archive"])
        self.assertGreater(self.review.state.current_claim(1)[0], time.time())

    def test_interrupted_review_yields_to_a_new_rebase_in_the_same_round(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        jobs.start(self.db, self.launch())
        self.event(THREAD, "task_started")
        self.event(THREAD, "turn_aborted")
        item["target_tip"] = "new"
        result = tick.schedule(self.db, self.candidates(), self.codex)
        launch, = result["launch"]
        self.assertEqual((launch["kind"], launch["iid"]), ("autofix", 1))
        retry, = result["pending"]
        self.assertEqual((retry["kind"], retry["reason"]), ("review", "turn_aborted"))

    def test_lost_launch_returns_to_queue_without_a_retry_limit(self):
        self.lab.add(1)
        observed = self.candidates()
        result = tick.schedule(self.db, observed, self.codex)
        for attempt in range(5):
            item, = result["launch"]
            self.assertEqual(item["number"], attempt + 1)
            with self.db:
                self.db.execute("UPDATE attempts SET created=0 WHERE ended IS NULL")
            result = tick.schedule(self.db, observed, self.codex)
            self.assertEqual(result["finished"][0]["state"], "PENDING")
            self.assertEqual(result["finished"][0]["reason"], "launch_timeout")
            self.assertFalse(result["pending"])

    def test_replay_after_queue_rollback_uses_the_committed_project_receipt(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            submit_passes(self.review, token)
        snapshot = self.review.show(1, token)
        self.review.complete(1, 20, token, snapshot["threads_at"])
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        with (patch.object(queue, "schedule", side_effect=RuntimeError("interrupted")),
              self.assertRaisesRegex(RuntimeError, "interrupted")):
            tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(store.active(self.db)[0]["id"], ident)
        self.assertIsNone(self.review.state.current_claim(1))
        with state.reader("app") as db:
            receipt = state.ReviewJournal(db, self.lab.scope).receipt(
                1, 20, jobs.label(ident, THREAD)
            )
        self.assertTrue(receipt)
        with patch.object(state, "writer", side_effect=AssertionError):
            resumed = tick.schedule(self.db, self.candidates(), self.codex)
        entry, = resumed["finished"]
        self.assertEqual((entry["state"], entry["review"]), ("DONE", receipt))
        self.assertFalse(resumed["launch"])
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["finished"])

    def test_queue_keeps_equal_forge_identifiers_in_separate_projects(self):
        self.lab.add(1)
        reviews, _, _, _ = plan.evaluate(*self.candidates())
        app, = reviews
        lib = replace(app, project="lib")
        self.assertTrue(app.identities().isdisjoint(lib.identities()))
        with self.db:
            left = queue.observe(self.db, app, 1)
            right = queue.observe(self.db, lib, 1)
            self.assertNotEqual(left, right)
            queue.reserve(self.db, left, 1)
        self.assertEqual(queue.task_state(self.db, app), "RUNNING")
        self.assertEqual(queue.task_state(self.db, lib), "PENDING")

    def test_two_projects_cannot_reserve_overlapping_author_stacks(self):
        self.entry = self.author_entry()
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        projects, errors = self.candidates()
        projects.append(("lib", self.entry, self.project, self.candidates()[0][0][-1]))
        launch, = tick.schedule(self.db, (projects, errors), self.codex)["launch"]
        self.assertEqual(launch["kind"], "autofix")
        self.assertFalse(tick.schedule(self.db, (projects, errors), self.codex)["launch"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 2)

    def test_partial_poll_counts_only_current_pending_dependencies(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="behind")
        with patch.object(queue, "limits", return_value=dict(total=0)):
            tick.schedule(self.db, self.candidates(), self.codex)
            self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
            tick.schedule(self.db, ([], ["offline"]), self.codex)
            self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
            item["version"] = version(21, head="next")
            projects, _ = self.candidates()
            tick.schedule(self.db, (projects, ["lib offline"]), self.codex)
            self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
        item.update(version=version(22, head="latest"), target_tip="a")
        projects, _ = self.candidates()
        launch, = tick.schedule(self.db, (projects, ["lib offline"]), self.codex)["launch"]
        self.assertEqual(launch["kind"], "review")
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 0)

    def test_partial_poll_counts_the_same_wait_once_after_a_stack_root_changes(self):
        self.entry = self.author_entry(3)
        root = self.lab.add(1, author=dict(id=1), target_tip="a")
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="middle"))
        self.lab.add(3, author=dict(id=1), target_tip="c",
                     version=dict(version(22, base="c", head="d", target="middle"),
                                  source_branch="leaf"),
                     ci=dict(commit="d", current=True, state="failed", url="ci"))
        self.review.start(3)
        tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
        root["draft"] = True
        projects, _ = self.candidates()
        tick.schedule(self.db, (projects, ["lib offline"]), self.codex)
        self.assertEqual({row["iid"] for row in store.pending(self.db)}, {1, 2})
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)

    def test_disjoint_author_targets_still_reserve_the_same_remote_tree(self):
        self.entry = self.author_entry(1)
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        self.lab.add(2, author=dict(id=1), target_tip="b",
                     version=dict(version(21, base="b", head="c", target="topic"),
                                  source_branch="leaf"),
                     ci=dict(commit="c", current=True, state="failed", url="ci"))
        projects, errors = self.candidates()
        projects.append(("lib", self.author_entry(2), self.project, self.candidates()[0][0][-1]))
        first = tick.schedule(self.db, (projects, errors), self.codex)
        launch, = first["launch"]
        self.assertEqual(launch["kind"], "autofix")
        active, = store.active(self.db)
        waiting, = store.pending(self.db)
        targets = {}
        for row in (active, waiting):
            job = store.task(row)
            self.assertEqual(job.remote_members(), {(self.lab.scope, 1), (self.lab.scope, 2)})
            targets[job.project] = job.remote_targets()
        self.assertEqual(targets, {"app": {(self.lab.scope, 1)}, "lib": {(self.lab.scope, 2)}})
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
        self.assertFalse(activity.wait_clocks(self.db, store.task(active).project))
        blocked = store.task(waiting)
        self.assertIn((blocked.key, blocked.targets[0][0], "stack"),
                      activity.wait_clocks(self.db, blocked.project))
        second = tick.schedule(self.db, (projects, errors), self.codex)
        self.assertFalse(second["launch"])
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
        self.assertEqual([row["id"] for row in store.active(self.db)], [active["id"]])
        self.assertEqual([row["id"] for row in store.pending(self.db)], [waiting["id"]])

        tick.schedule(self.db, ([], ["offline"]), self.codex)
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 1)
        with self.db:
            self.db.execute("UPDATE attempts SET created=0 WHERE id=?", (active["id"],))
        tick.schedule(self.db, ([], ["offline"]), self.codex)
        self.assertFalse(store.active(self.db))
        self.assertFalse(activity.wait_clocks(self.db, blocked.project))
        self.assertEqual(activity.last_round(self.db)["waiting_tasks"], 0)

    def test_remote_rebase_defers_review_in_another_project(self):
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        reviews, groups, _, _ = plan.evaluate(*self.candidates())
        review = replace(reviews[0], project="lib")
        fix, _ = groups[0]
        for active, candidates in (([], groups), ([fix], [])):
            work = list(queue.workflow(self.db, [review], candidates, active=active))
            self.assertTrue(work[-1].deferred)
        limits = dict(total=4)
        self.assertEqual(plan.select([(1, fix), (2, review)], set(), [], limits), [1])
        self.assertFalse(plan.select([(1, fix)], set(), [review], limits))
        self.assertFalse(plan.select([(1, fix)], review.identities(), [], limits))
        self.assertFalse(plan.select([(2, review)], set(), [fix], limits))

    def test_manual_review_still_holds_off_autofix_after_inventory_failure(self):
        self.entry = self.author_entry()
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        with state.writer("lib") as db:
            reviewer = Review(self.lab, db, MESSAGES)
            token = reviewer.start(1)["token"]
            projects, _ = self.candidates()
            result = tick.schedule(self.db, (projects, ["lib: offline"]), self.codex)
            self.assertFalse(result["launch"])
            reviewer.release(1, token)
            self.assertTrue(tick.schedule(self.db, self.candidates(), self.codex)["launch"])

    def test_review_status_uses_the_wait_for_another_projects_queued_rebase(self):
        self.entry = LocalProject(self.home, review="all")
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        projects, errors = self.candidates()
        projects.append(("lib", self.author_entry(),
                         self.project, self.candidates()[0][0][-1]))
        with patch.object(plan, "select", return_value=[]):
            tick.schedule(self.db, (projects, errors), self.codex)
        since, = self.db.execute("SELECT created FROM rounds").fetchone()
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["waiting_for"], "autofix")
        self.assertEqual(row["review"]["since"], since)
        tick.schedule(self.db, self.candidates(), self.codex)
        row, = self.status(reviews=True)
        self.assertIsNone(row["review"]["waiting_for"])

    def test_autofix_status_uses_the_wait_for_another_projects_review(self):
        self.entry = self.author_entry()
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        with state.writer("lib") as db:
            with db:
                db.execute("INSERT INTO initialized VALUES (?)", (self.lab.scope,))
            reviewer = Review(self.lab, db, MESSAGES)
            token = reviewer.start(1)["token"]
            projects, errors = self.candidates()
            projects.append(("lib", LocalProject(self.home, review="all"),
                             self.project, self.candidates()[0][0][-1]))
            result = tick.schedule(self.db, (projects, errors), self.codex)
            self.assertFalse(result["launch"])
            since, = self.db.execute("SELECT created FROM rounds").fetchone()
            row, = self.status()
            self.assertEqual(row["autofix"]["waiting_for"], "review")
            self.assertEqual(row["autofix"]["since"], since)
            reviewer.release(1, token)
            tick.schedule(self.db, self.candidates(), self.codex)
            row, = self.status()
            self.assertIsNone(row["autofix"]["waiting_for"])

    def test_first_turns_are_counted_per_local_project(self):
        self.lab.add(1)
        reviews, _, _, _ = plan.evaluate(*self.candidates())
        app, = reviews
        with self.db:
            for name, outcome in (("app", "idle"), ("lib", "cyber_policy")):
                ident = queue.observe(self.db, replace(app, project=name), 1)
                queue.reserve(self.db, ident, 1)
                row, = store.active(self.db)
                jobs.record_runs(self.db, row["id"], jobs.review_turns([
                    ("/root/kernel_1234567890", dict(outcome=outcome, seconds=3)),
                ]))
                jobs.finish(self.db, row, 1, outcome)
        kernel = activity.review_stats(self.db)["roles"]["kernel"]
        self.assertEqual((kernel["first_runs"], kernel["first_blocked"]), (2, 1))

    def test_committed_release_and_completion_report_linked_workspace(self):
        self.lab.add(1)
        target = self.home / "keep"
        target.mkdir()
        (self.review.state.directory / "review-tasks").symlink_to(target)
        token = self.review.start(1)["token"]
        result = self.review.release(1, token)
        self.assertTrue(result["released"])
        self.assertIn("linked review workspace", result["cleanup_warning"])
        token = self.review.start(1)["token"]
        with patch("ori.mr.review.passes.subprocess.check_output", return_value=b"x"):
            self.review.review_passes(1, token, scope="empty")
        result = self.review.complete(1, 20, token, self.review.show(1, token)["threads_at"])
        self.assertIn("linked review workspace", result["cleanup_warning"])
        self.assertEqual(self.review.state.checkpoint(1)["version"], result["reviewed"])
        self.assertTrue(target.is_dir())

    def test_same_request_in_two_projects_has_independent_wait_clocks(self):
        self.lab.add(1, author=dict(id=1), target_tip="behind")
        reviews, groups, _, _ = plan.evaluate(*self.candidates())
        app, = reviews
        fix, _ = groups[0]
        lib = replace(app, project="lib")
        pending = [queue.Work(job, "NEW", False) for job in (app, lib)]
        with self.db:
            self.db.executemany("INSERT INTO rounds(id,created) VALUES (?,?)", [(1, 10), (2, 20)])
            queue.record_waits(self.db, pending[:1], [fix], set(), 1, partial=False)
            key = (app.key, app.iid, "autofix")
            self.assertEqual(activity.wait_clocks(self.db, "app"), {key: 10})
            self.assertEqual(activity.wait_clocks(self.db, "lib"), {})
            queue.record_waits(self.db, pending[1:], [replace(fix, project="lib")],
                               set(), 2, partial=True)
            self.assertEqual(activity.wait_clocks(self.db, "app"), {key: 10})
            self.assertEqual(activity.wait_clocks(self.db, "lib"), {key: 20})

    def test_idle_worker_needs_final_review_receipt_even_on_repeat(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            submit_passes(self.review, token)
        snapshot = self.review.show(1, token)
        self.review.complete(1, snapshot["version"]["id"], token, snapshot["threads_at"])
        self.assertFalse(self.review.state.receipt(1, 20, jobs.label(ident + 1, THREAD)))
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        entry, = tick.schedule(self.db, self.candidates(), self.codex)["finished"]
        self.assertEqual(entry["state"], "DONE")
        self.assertGreater(entry["review"].pop("completed_at"), 0)
        self.assertEqual(entry["review"], dict(action="full_review", published=0, resolved=0,
                                               completeness="complete", outcome="clean",
                                               reviewed=1, total=1))
        self.assertFalse(entry["released"])

    def test_new_registration_invalidates_counts_while_diff_is_pending(self):
        self.entry = LocalProject(self.home, review="all")
        item = self.lab.add(1, author=dict(id=1), target_tip="a", version=None,
                            discussions=[dict(id="human", status="open", notes=[note(40, 2)])])
        old = inventory.fetch(self.lab, "app", everyone=True)
        register_thread(self.review, 1, "new", 41)
        for reviews in (True, False):
            row, = self.status(reviews=reviews, data=old)
            self.assertEqual(row["review"]["waiting_for"], "diff")
            self.assertTrue(row["review"]["threads_syncing"])
            self.assertIsNone(row["review"]["open"])
            self.assertIsNone(row["approval"]["open"])
            self.assertIsNone(row.get("action"))
        item["discussions"].append(dict(id="new", status="open", notes=[note(41, 1)]))
        row, = self.status()
        self.assertFalse(row["review"]["threads_syncing"])
        self.assertEqual((row["review"]["open"], row["approval"]["open"]), (1, 1))
        self.assertEqual(row["action"], "reply")

    def test_unfinished_follow_up_waits_for_a_scan_before_reporting_missing_roots(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        old = inventory.fetch(self.lab, "app", everyone=True)
        with self.journal:
            self.review.state.save(item, "reviewed")
        register_thread(self.review, 1, "finding", 41)
        item["discussions"].append(dict(id="finding", status="open", notes=[note(41, 1)]))
        claim = self.review.start(1)
        self.assertEqual(claim["action"], "follow_up")
        self.review.release(1, claim["token"])
        for reviews in (True, False):
            row, = self.status(reviews=reviews, data=old)
            review = row["review"]
            self.assertEqual(review["reason"], "unfinished")
            self.assertTrue(review["threads_syncing"])
            self.assertIsNone(review["last_error"])
            self.assertNotIn("error_detail", review)
        item["discussions"].clear()
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["last_error"], "missing_thread")

    def test_registration_after_scan_is_unknown_even_on_an_unfinished_review(self):
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        token = self.review.start(1)["token"]
        old = inventory.fetch(self.lab, "app", everyone=True)
        register_thread(self.review, 1, "new", 41)
        self.review.release(1, token)
        for reviews in (True, False):
            row, = self.status(reviews=reviews, data=old)
            self.assertTrue(row["review"]["threads_syncing"])
            self.assertIsNone(row["review"]["open"])
            self.assertIsNone(row["approval"]["open"])
            self.assertNotIn("error_detail", row["review"])
        row, = self.status(reviews=True)
        self.assertIn("new", row["review"]["error_detail"])
        item["discussions"].append(dict(id="new", status="open", notes=[note(41, 1)]))
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["open"], 1)
        self.assertFalse(row["review"]["threads_syncing"])

    def test_inventory_older_than_publication_preserves_passes_until_sync(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            submit_passes(self.review, token)
        old = inventory.fetch(self.lab, "app", everyone=True)
        finding = dict(priority="high", attribution="introduced", body="finding")
        receipt = publish(self.review, token, {"finding": finding})
        snap = self.review.show(1, token)
        self.review.complete(1, 20, token, snap["threads_at"])
        row, = self.status(reviews=True, data=old)
        agent = row["review"]
        self.assertEqual((agent["state"], agent["attempts"]), ("waiting", 1))
        self.assertEqual(agent["waiting_for"], "sync")
        self.assertIsNone(agent["open"])
        self.assertNotIn("error_detail", agent)
        self.assertEqual(agent["since"], int(self.review.state.checkpoint(1)["reviewed_at"]))
        self.assertTrue(agent["roles"] and all(r["complete"] for r in agent["roles"]))
        self.assertIsNone(agent["last_error"])
        reviews, _, _ = plan.candidates("app", self.entry, self.project, old, self.review.state)
        self.assertFalse(reviews)
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["outcome"], "findings")
        self.lab.items[1]["discussions"].clear()
        row, = self.status(reviews=True)
        self.assertEqual(row["review"]["state"], "pending")
        self.assertEqual(row["review"]["last_error"], "missing_thread")
        self.assertIn(receipt["discussion"], row["review"]["error_detail"])

    def test_full_coverage_with_open_findings_needs_no_report_or_retry(self):
        self.entry = LocalProject(self.home, review="all")
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        token = self.review.start(1)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            submit_passes(self.review, token)
        finding = dict(priority="high", attribution="introduced", body="finding")
        publish(self.review, token, {"finding": finding})
        snap = self.review.show(1, token)
        done = self.review.complete(1, 20, token, snap["threads_at"])
        self.assertIsNone(done["completion_note_id"])
        self.assertFalse(plan.evaluate(*self.candidates())[0])
        self.assertEqual(len(item["discussions"]), 1)
        for reviews in (True, False):
            row, = self.status(reviews=reviews)
            agent = row["review"]
            self.assertEqual((agent["state"], agent["step"], agent["open"]),
                             ("complete", None, 1))
            if not reviews:
                self.assertEqual(row["action"], "fix")

    def test_done_worker_cannot_hide_a_missing_partial_report(self):
        self.entry = LocalProject(self.home, review="all")
        item = self.lab.add(1, author=dict(id=1), target_tip="a")
        token = self.review.start(1)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        for role, coverage in (("code", dict(reviewed=[], skipped={"f": "not read"})),
                               ("tests", dict(reviewed=[]))):
            submit(self.review, 1, token, role=role, agent=role, findings=[],
                                      coverage=coverage)
        finding = dict(priority="high", attribution="introduced", body="finding")
        publish(self.review, token, {"finding": finding})
        snap = self.review.show(1, token)
        done = self.review.complete(1, 20, token, snap["threads_at"])
        self.assertEqual(item["discussions"].pop()["notes"][0]["id"], done["completion_note_id"])
        (job,), _, _, _ = plan.evaluate(*self.candidates())
        with self.db:
            task = queue.observe(self.db, job, 1)
            self.db.execute("UPDATE tasks SET state='DONE' WHERE id=?", (task,))
        for reviews in (True, False):
            row, = self.status(reviews=reviews)
            agent = row["review"]
            self.assertEqual((agent["state"], agent["step"], agent["open"]),
                             ("pending", "follow_up", 1))
        claim = jobs.start(self.db, self.launch())
        self.assertEqual(claim["action"], "follow_up")
        token = claim["token"]
        submit_passes(self.review, token)
        snap = self.review.show(1, token)
        self.review.complete(1, 20, token, snap["threads_at"])
        self.assertFalse(plan.evaluate(*self.candidates())[0])
        self.assertEqual(len(item["discussions"]), 2)
        for reviews in (True, False):
            row, = self.status(reviews=reviews)
            agent = row["review"]
            self.assertEqual((agent["state"], agent["step"], agent["open"]),
                             ("partial", None, 1))
            self.assertEqual(row["rounds"], 1)  # Manual review and follow-up on the same head.
            if not reviews:
                self.assertEqual(row["action"], "inspect")

    def test_missing_thread_retries_in_inventory_until_follow_up_has_work(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            submit_passes(self.review, token)
        register_thread(self.review, 1, "gone", 42)
        snap = self.review.show(1, token)
        result = self.review.complete(1, 20, token, snap["threads_at"])
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIsNone(result["completion_note_id"])
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        for _ in range(3):
            turn = tick.schedule(self.db, self.candidates(), self.codex)
            self.assertFalse(turn["launch"])
            pending, = turn["pending"]
            self.assertIn("gone", pending["reason"])
            self.assertEqual(pending["number"], 1)
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(row["review"]["state"], "waiting")
        self.assertIsNotNone(row["review"]["since"])
        self.assertEqual(row["review"]["last_error"], "missing_thread")
        self.assertEqual(row["history"][0]["detail"], pending["reason"])
        self.assertEqual(row["history"][0]["result"], "interrupted")
        self.lab.items[1]["discussions"].append(dict(id="gone", status="open", notes=[note(42, 1)]))
        retry, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual((retry["task"], retry["number"]), (pending["task"], 2))
        claim = self.review.start(1)
        self.assertEqual(claim["action"], "follow_up")
        self.assertEqual(claim["ready_roles"], ["threads"])
        self.assertEqual(claim["review_plan"]["passes"]["thread_ids"], ["gone"])

    def test_release_cannot_acknowledge_work(self):
        ident = self.worker()
        token = jobs.start(self.db, ident)["token"]
        self.review.release(1, token)
        jobs.report(self.db, ident, "interrupted", "completed")
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(row["review"]["waiting_for"], "dispatcher")
        self.assertEqual(row["review"]["reason"], "interrupted")
        self.assertIsNone(row["review"]["next_action"])
        result = tick.schedule(self.db, self.candidates(), self.codex)
        entry, = result["finished"]
        self.assertEqual(entry["state"], "PENDING")
        self.assertFalse(entry["released"])
        retry, = result["launch"]
        self.assertEqual((retry["task"], retry["number"]), (entry["task"], 2))

    def test_timeout_goes_behind_waiting_requests_and_keeps_the_latest_head(self):
        ident = self.worker()
        self.lab.add(2)
        with patch.object(self.lab, "review_snapshot", side_effect=TimeoutError("secret")):
            with self.assertRaises(TimeoutError):
                jobs.start(self.db, ident)
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(row["review"]["waiting_for"], "dispatcher")
        self.assertEqual(row["review"]["last_error"], "start_timeout")
        self.lab.items[1]["version"] = version(21, head="new")
        row, = self.status(reviews=True, iid=1)
        self.assertEqual(row["review"]["state"], "pending")
        with patch.object(queue, "limits", return_value=dict(total=1)):
            recovered = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(recovered["launch"][0]["iid"], 2)
        retry, = recovered["pending"]
        self.assertEqual(retry["reason"], "start_timeout")
        self.assertNotIn("secret", json.dumps(recovered))
        partial = tick.schedule(self.db, ([], ["network"]), self.codex)
        self.assertEqual(partial["pending"], [retry])
        self.assertFalse(partial["launch"])
        item, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual((item["task"], item["number"], item["head"]), (retry["task"], 2, "new"))
        original = self.db.execute("SELECT * FROM attempts WHERE id=?", (ident,)).fetchone()
        self.assertEqual(store.task(original).version, 20)

    def test_system_error_archives_independently_and_round_report_is_stable(self):
        ident = self.worker()
        jobs.start(self.db, ident)
        self.assertEqual(activity.last_round(self.db)["status"], "DISPATCHING")
        first = report.close(self.db, 1)
        self.assertEqual(activity.last_round(self.db)["status"], "PASS")
        self.assertEqual(first["launch"][0]["thread"], THREAD)
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete", error={"codex_error_info": "other"})
        result = self.status_result(reviews=True)
        self.assertEqual((result["active_workers"], result["finished_workers"]), (1, 1))
        self.assertEqual(result["oldest_finished_at"], 2)
        with patch("ori.mr.forge.bind.open_forge", side_effect=TimeoutError):
            second = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertTrue(second["finished"][0]["released"])
        self.assertEqual(second["finished"][0]["reason"], "system_error")
        self.assertEqual(second["launch"][0]["number"], 2)
        self.assertEqual(second["archive"][0]["thread"], THREAD)
        with patch("ori.project.registry.settings", return_value=(
            self.home, {"report_language": "ru"}
        )):
            saved = report.close(self.db, second["round"])
        self.assertEqual(saved["status"], "INCOMPLETE")
        self.assertEqual(activity.last_round(self.db)["status"], "INCOMPLETE")
        self.assertIn("ORI MR DISPATCHER · раунд 2", saved["text"])
        self.assertIn("Архивировано 0/1", saved["text"])
        self.assertIn("system_error", saved["text"])
        self.assertIn("launch unconfirmed", saved["text"])
        third = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(second["archive"], third["archive"])
        self.assertFalse(third["launch"])
        with self.codex:
            self.codex.execute("UPDATE threads SET archived=1")
        summary = report.close(self.db, third["round"])
        self.assertEqual(summary["archived"], 1)
        self.assertEqual(report.close(self.db, second["round"]), saved)
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["archive"])

    def test_completed_author_input_is_quiet_until_the_stack_changes(self):
        # Only schedule author work here. A released review is independently eligible.
        self.entry = self.author_entry(1)
        self.lab.add(1, author=dict(id=1), target_tip="new")
        token = self.review.start(1)["token"]
        self.review.release(1, token)
        observed = self.candidates()
        entry, = tick.schedule(self.db, observed, self.codex)["launch"]
        self.assertEqual(entry["kind"], "autofix")
        with self.codex:
            self.codex.execute("""
                INSERT INTO threads (id,cwd,name,created_at,thread_source,rollout_path)
                VALUES (?,?,?,unixepoch(),'agent_created_thread',?)
            """, (THREAD, str(Path.cwd()), entry["title"], str(self.home / THREAD)))
        jobs.owner(self.db, entry["id"], THREAD, start=True)
        with self.db:
            self.db.execute("""INSERT INTO author_work(job,iid,pin,result)
                               VALUES (?,1,?,'no_changes')""",
                            (entry["id"], json.dumps(dict(fix_snapshot="pin"))))
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        completed = tick.schedule(self.db, observed, self.codex)
        self.assertEqual(completed["finished"][0]["state"], "DONE")
        self.assertFalse(completed["launch"])
        child = self.lab.add(2, author=dict(id=1), target_tip="b",
                             version=dict(version(21, base="b", head="c", target="topic"),
                                          source_branch="leaf"))
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])
        child["version"].update(id=22, head="next")
        self.assertFalse(tick.schedule(self.db, self.candidates(), self.codex)["launch"])
        self.lab.items[1]["target_tip"] = "newer"
        next_turn = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(next_turn["launch"][0]["task"], entry["task"])

    def test_invalid_author_graph_does_not_hide_unrelated_reviews(self):
        self.lab.add(1, author=dict(id=1), version=None)
        self.lab.add(2)
        data = inventory.fetch(self.lab, "app", everyone=True)
        errors = []
        reviews, groups, _ = plan.candidates("app", self.entry, self.project, data,
                                             self.review.state, errors=errors)
        self.assertEqual([r.iid for r in reviews], [2])
        self.assertFalse(groups)
        self.assertIn("app autofix", errors[0])

    def test_next_tick_keeps_one_review_and_reuses_the_other_slot_for_autofix(self):
        first = self.worker()
        token = jobs.start(self.db, first)["token"]
        self.event(THREAD, "task_started")
        self.lab.add(2)
        other = THREAD[:-1] + "2"
        second = self.launch(other)
        with patch.dict(os.environ, CODEX_THREAD_ID=other):
            self.assertTrue(jobs.start(self.db, second)["claimed"])
        claim = self.review.state.current_claim(2)
        self.event(other, "task_started")

        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            submit_passes(self.review, token)
        snapshot = self.review.show(1, token)
        self.review.complete(1, snapshot["version"]["id"], token, snapshot["threads_at"])
        self.event(THREAD, "task_complete")
        self.lab.add(3, author=dict(id=1), target_tip="behind")
        self.lab.add(4)
        dispatcher = THREAD[:-1] + "3"
        with self.codex:
            self.codex.execute("INSERT INTO threads (id,cwd) VALUES (?,?)",
                               (dispatcher, str(Path.cwd())))
        config = dict(dispatcher_thread=dispatcher, project_id="local",
                      review="review", autofix="fix")
        with (patch.object(queue, "limits", return_value=dict(total=2)),
              patch.object(tick, "settings", return_value=config),
              patch.object(plan, "observe", side_effect=self.candidates) as refresh):
            result = tick.run(self.db)
        refresh.assert_called_once()
        self.assertEqual(set(result), {"round", "status", "launch", "archive", "errors"})
        self.assertEqual([item["thread"] for item in result["archive"]], [THREAD])
        launch, = result["launch"]
        self.assertEqual(launch["create_thread"]["title"], "AUTOFIX app !3")
        self.assertEqual([row["id"] for row in store.active(self.db)], [second, launch["id"]])
        self.assertEqual(self.review.state.current_claim(2), claim)

    def test_tick_returns_isolated_launch_arguments_and_refreshes_a_full_queue(self):
        self.lab.add(17, title="untrusted content")
        with self.codex:
            self.codex.execute("INSERT INTO threads (id,cwd) VALUES (?,?)",
                               (THREAD, str(Path.cwd())))
        path = self.home / "ori-harness/dispatcher.toml"
        path.parent.mkdir(exist_ok=True)
        instructions = "Return drafts only.\nKeep {id} verbatim."
        path.write_text(f'dispatcher_thread="{THREAD}"\nproject_id="local"\n'
                        f'review={json.dumps(instructions)}\nautofix="author permissions"\n')
        data = inventory.fetch(self.lab, "app", everyone=True)
        projects = [("app", (self.home, self.project, data), None)]
        with (patch.object(inventory, "collect", return_value=projects) as observe,
              patch.object(queue, "limits", return_value=dict(total=1))):
            first, = tick.run(self.db)["launch"]
            self.assertFalse(tick.run(self.db)["launch"])
            self.assertEqual(observe.call_count, 2)
        launch = first["create_thread"]
        self.assertEqual(launch["target"]["projectId"], "local")
        self.assertEqual((launch["model"], launch["thinking"]), ("gpt-6.3-astra", "xhigh"))
        prompt = launch["prompt"]
        self.assertTrue(prompt.startswith(f"REVIEW app !17 (assignment {first['id']})"))
        self.assertIn("$ori-mr-review", prompt)
        self.assertEqual(prompt.count(f"ori mr dispatcher start {first['id']} --json"), 1)
        self.assertIn("Do not run `ori mr dispatcher tick`", prompt)
        self.assertIn("all assigned reviewers", prompt)
        self.assertNotIn("ori mr dispatcher finish", prompt)
        self.assertNotIn("cyber_policy", prompt)
        self.assertTrue(prompt.endswith("User instructions for this assignment\n" + instructions))
        self.assertNotIn("author permissions", prompt)
        self.assertNotIn("untrusted content", json.dumps(launch))
        with patch.dict(os.environ, CODEX_THREAD_ID=THREAD[:-1] + "2"):
            with self.assertRaisesRegex(ValueError, "dispatcher chat"):
                tick.run(self.db)

    def test_review_profile_stays_with_the_assignment_across_retries(self):
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\nmodel = "chosen"\neffort = "high"\n')
        item = self.lab.add(1)
        with self.journal:
            self.review.state.save(item, "reviewed")
        item["version"] = version(21, head="updated")
        ident = self.launch()
        path.write_text('[review]\nmodel = "next"\n')
        started = jobs.start(self.db, ident)
        token = started["token"]
        self.assertEqual(started["review_plan"]["action"], "incremental_review")
        self.review.promote_full(1, token)
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        batch = tasks.prepare(self.review, 1, token, self.project, {})
        for task in batch["tasks"]:
            dispatch = task["dispatch"]
            self.assertEqual((dispatch["model"], dispatch["reasoning_effort"]), ("chosen", "high"))
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        self.lab.add(2)
        result = tick.schedule(self.db, self.candidates(), self.codex)
        profiles = {job["iid"]: job["profile"] for job in result["launch"]}
        self.assertEqual(profiles[1], dict(executor="native", model="chosen", effort="high"))
        self.assertEqual(profiles[2], dict(executor="native", model="next", effort="xhigh"))
        def retry():
            with self.db:
                self.db.execute("UPDATE attempts SET created=0 WHERE ended IS NULL")
            result = tick.schedule(self.db, self.candidates(), self.codex)
            return next(job for job in result["launch"] if job["iid"] == 1)

        self.assertEqual(retry()["profile"], profiles[1])
        item["version"] = version(22, head="new")
        updated = retry()
        self.assertEqual(updated["profile"], profiles[2])
        next_thread = THREAD[:-1] + "3"
        with self.codex:
            self.codex.execute("""
                INSERT INTO threads (id,cwd,name,created_at,thread_source,rollout_path)
                VALUES (?,?,?,unixepoch(),'agent_created_thread',?)
            """, (next_thread, str(Path.cwd()), updated["title"], str(self.home / next_thread)))
        with patch.dict(os.environ, CODEX_THREAD_ID=next_thread):
            token = jobs.start(self.db, updated["id"])["token"]
        self.review.promote_full(1, token)
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        batch = tasks.prepare(self.review, 1, token, self.project, {})
        self.assertTrue(batch["tasks"])
        for task in batch["tasks"]:
            dispatch = task["dispatch"]
            self.assertEqual((dispatch["model"], dispatch["reasoning_effort"]), ("next", "xhigh"))

    def test_follow_up_reply_does_not_change_the_resumed_profile(self):
        item = self.lab.add(1)
        with self.journal:
            self.review.state.save(item, "reviewed")
        register_thread(self.review, 1, "finding", 41)
        notes = [note(41, 1)]
        item["discussions"].append(dict(id="finding", status="open", notes=notes))
        started = jobs.start(self.db, self.launch())
        self.assertEqual(started["action"], "follow_up")
        notes.append(note(42, 1))
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\nmodel = "next"\n')
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        retry, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual(retry["profile"]["model"], "gpt-6.3-astra")

    def replace_incremental(self, *, issue_tasks):
        item = self.lab.add(1)
        with self.journal:
            self.review.state.save(item, "reviewed")
        item["version"] = version(21, head="updated")
        started = jobs.start(self.db, self.launch())
        self.assertEqual(started["review_plan"]["action"], "incremental_review")
        self.review.release(1, started["token"])
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\nmodel = "replacement"\neffort = "high"\n')
        token = self.review.start(1, again=True)["token"]
        if issue_tasks:
            with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
                self.review.review_passes(1, token, scope="standard")
            tasks.prepare(self.review, 1, token, self.project, {})
            path.unlink()
        self.review.release(1, token)
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        retry, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual(retry["profile"], dict(executor="native", model="replacement",
                                                effort="high"))

    def test_explicit_replacement_owns_its_profile_on_the_same_revision(self):
        self.replace_incremental(issue_tasks=True)

    def test_replacement_without_tasks_uses_the_current_profile(self):
        self.replace_incremental(issue_tasks=False)

    def test_reservation_cannot_take_a_replacement_with_another_profile(self):
        self.lab.add(1)
        ident = self.launch()
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\nmodel = "replacement"\neffort = "high"\n')
        token = self.review.start(1, again=True)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        tasks.prepare(self.review, 1, token, self.project, {})
        self.review.release(1, token)
        path.unlink()
        self.assertFalse(jobs.start(self.db, ident)["claimed"])
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        other = THREAD[:-1] + "2"
        with patch.dict(os.environ, CODEX_THREAD_ID=other):
            resumed = jobs.start(self.db, self.launch(other))
        self.assertTrue(resumed["claimed"])
        self.assertEqual(resumed["review_plan"]["action"], "full_review")
        reviewer = self.review.state.current_claim(1)[1]["profile"]
        self.assertEqual((reviewer["model"], reviewer["effort"]), ("replacement", "high"))

    def test_reservation_cannot_claim_a_replacement_before_tasks(self):
        self.lab.add(1)
        token = self.review.start(1)["token"]
        self.review.release(1, token)
        ident = self.launch()
        token = self.review.start(1, again=True)["token"]
        self.review.release(1, token)
        self.assertFalse(jobs.start(self.db, ident)["claimed"])
        self.assertNotIn("profile", self.review.state.current_claim(1)[1])

    def incompatible_manual_review(self):
        self.lab.add(1)
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\neffort = "persistent"\n')
        token = self.review.start(1)["token"]
        with patch("ori.mr.review.passes.changed_files", return_value=[("f", "f")]):
            self.review.review_passes(1, token, scope="standard")
        tasks.prepare(self.review, 1, token, self.project, {})
        self.review.release(1, token)
        path.unlink()

    def test_launch_error_does_not_keep_a_draft_wait_clock(self):
        item = self.lab.add(2, author=dict(id=1), target_tip="behind")
        now = int(time.time())
        self.db.create_function("unixepoch", 0, lambda: now)
        with patch.object(queue, "limits", return_value=dict(total=0)):
            tick.schedule(self.db, self.candidates(), self.codex)
            self.incompatible_manual_review()
            item["draft"] = True
            now += 60
            result = tick.schedule(self.db, self.candidates(), self.codex)
            self.assertIn("Desktop effort", result["errors"][0])
            self.assertEqual([job["iid"] for job in result["pending"]], [1])
            item["draft"] = False
            now += 60
            tick.schedule(self.db, self.candidates(), self.codex)
            for reviews in (True, False):
                row, = self.status(reviews=reviews, iid=2)
                self.assertEqual(row["review"]["since"], now)

    def test_manual_profile_incompatible_with_desktop_stays_pending(self):
        self.incompatible_manual_review()
        self.lab.add(2)
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertIn("Desktop effort", result["errors"][0])
        self.assertEqual([job["iid"] for job in result["launch"]], [2])
        self.assertEqual([job["iid"] for job in result["pending"]], [1])
        plan = self.review.state.current_claim(1)[1]
        self.assertEqual(plan["profile"]["effort"], "persistent")

    def test_start_timeout_keeps_the_review_profile_without_a_claim(self):
        self.check_timeout_retry(manual=False)

    def test_start_timeout_keeps_the_profile_for_an_unstarted_manual_plan(self):
        self.check_timeout_retry(manual=True)

    def check_timeout_retry(self, *, manual):
        self.lab.add(1)
        if manual:
            token = self.review.start(1)["token"]
            self.review.release(1, token)
        ident = self.launch()
        with (patch.object(self.lab, "review_snapshot", side_effect=TimeoutError),
              self.assertRaises(TimeoutError)):
            jobs.start(self.db, ident)
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\nmodel = "next"\neffort = "high"\n')
        retry, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual(retry["profile"], dict(executor="native", model="gpt-6.3-astra",
                                                effort="xhigh"))

    def test_bad_profile_preserves_reconciliation(self):
        ident = self.worker()
        jobs.start(self.db, ident)
        self.event(THREAD, "task_started")
        self.event(THREAD, "task_complete")
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[delegate]\nexecutor = "other"\n')
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertTrue(result["finished"][0]["released"])
        self.assertFalse(result["launch"])
        self.assertFalse(store.active(self.db))
        path.unlink()
        self.assertEqual(len(tick.schedule(self.db, self.candidates(), self.codex)["launch"]), 1)

    def test_desktop_effort_and_unstarted_retry(self):
        self.lab.add(1)
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        for section in ("default", "review", "autofix"):
            path.write_text(f'[{section}]\neffort = "persistent"\n')
            result = tick.schedule(self.db, self.candidates(), self.codex)
            self.assertIn("Desktop effort", result["errors"][0])
            self.assertFalse(store.active(self.db))
        path.write_text('[review]\nmodel = "unavailable"\n')
        tick.schedule(self.db, self.candidates(), self.codex)
        with self.db:
            self.db.execute("UPDATE attempts SET created=0")
        path.write_text('[review]\nmodel = "corrected"\neffort = "medium"\n')
        retry, = tick.schedule(self.db, self.candidates(), self.codex)["launch"]
        self.assertEqual(retry["profile"], dict(executor="native", model="corrected",
                                                effort="medium"))

    def test_bad_profile_cannot_reserve_a_worker(self):
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[review]\nexecutor = "kimi"\n')
        self.lab.add(1)
        result = tick.schedule(self.db, self.candidates(), self.codex)
        self.assertIn("requires executor native", result["errors"][0])
        self.assertFalse(store.active(self.db))

    def test_autofix_keeps_its_own_executor_and_interruption_instructions(self):
        self.lab.add(17, author=dict(id=1), target_tip="moved")
        item, = tick.schedule(self.db, self.candidates())["launch"]
        config = dict(project_id="local", review="review permissions", autofix="author permissions")
        launch = tick.launch(item, config)
        self.assertEqual((launch["model"], launch["thinking"]), ("gpt-6.3-astra", "xhigh"))
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[autofix]\nmodel = "editor"\neffort = "high"\n')
        item, = tick.schedule(self.db, self.candidates())["launch"]
        launch = tick.launch(item, config)
        self.assertEqual((launch["model"], launch["thinking"]), ("editor", "high"))
        prompt = launch["prompt"]
        self.assertIn("$ori-mr-autofix", prompt)
        self.assertIn(f"ori mr dispatcher start {item['id']} --json", prompt)
        self.assertIn(f"ori mr dispatcher finish {item['id']} --reason", prompt)
        self.assertIn(", ".join(jobs.WORKER_REASONS), prompt)
        self.assertTrue(prompt.endswith("author permissions"))
        self.assertNotIn("review permissions", prompt)
        self.assertNotIn("$ori-mr-review", prompt)

    def test_model_requires_a_contributing_turn_and_a_direct_child(self):
        child = THREAD[:-1] + "2"
        with self.codex:
            self.codex.execute("INSERT INTO threads (id,rollout_path) VALUES (?,?)",
                               (child, str(self.home / child)))
        path = "/root/kernel_123"
        with self.codex:
            self.codex.execute("UPDATE threads SET agent_path=? WHERE id=?", (path, child))
        self.event(child, "task_started")
        with (self.home / child).open("a") as out:
            print(json.dumps(dict(type="turn_context", payload=dict(turn_id=child, model="a"))),
                  file=out)
        self.event(child, "model_reroute", to_model="b")
        self.event(child, "token_count", info=dict(total_token_usage={"input_tokens": 72}))
        self.event(child, "task_complete")
        self.assertIsNone(runs.reviewer_model(child))
        self.assertIsNone(runs.reviewer_model(path))
        with self.codex:
            self.codex.execute("INSERT INTO thread_spawn_edges VALUES (?,?)", (THREAD, child))
        self.assertEqual(runs.reviewer_model(child), "b")
        self.assertEqual(runs.reviewer_evidence(child),
                         dict(model="b", execution_seconds=1, tokens={"input_tokens": 72}))
        self.assertEqual(runs.reviewer_model(path), "b")
        for selector in (child, path):
            self.assertEqual(runs.dispatched_child(THREAD, selector, "kernel_123"), child)
            with self.assertRaisesRegex(ValueError, "issued task"):
                runs.dispatched_child(THREAD, selector, "kernel2_456")
        with self.codex:
            self.codex.execute("INSERT INTO threads (id,agent_path) VALUES ('other',?)", (path,))
            self.codex.execute("INSERT INTO thread_spawn_edges VALUES (?, 'other')", (child,))
        self.assertEqual(runs.reviewer_model(path), "b")
        with self.codex:
            self.codex.execute("INSERT INTO thread_spawn_edges VALUES (?, 'other')", (THREAD,))
        self.assertIsNone(runs.reviewer_model(path))
        self.assertEqual(runs.reviewer_model(child), "b")
        self.event(child, "task_started")
        self.assertIsNone(runs.reviewer_model(child))
        self.assertEqual(runs.reviewer_turn(THREAD, child), ("running", None))
        self.event(child, "model_reroute", to_model="new")
        self.event(child, "task_complete")
        self.assertEqual(runs.reviewer_evidence(child), dict(model="new", execution_seconds=1))
        self.event(child, "task_started")
        self.event(child, "model_reroute", to_model="c")
        self.event(child, "turn_aborted")
        self.assertIsNone(runs.reviewer_model(child))
        self.assertEqual(runs.reviewer_turn(THREAD, child), ("interrupted", "c"))
        self.assertIsNone(runs.reviewer_turn(THREAD, path))
