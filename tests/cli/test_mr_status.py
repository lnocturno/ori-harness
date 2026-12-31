"""Personal status must not take work, mark reviews complete or lose human feedback."""

import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import ori.mr.state as mr_journal
import ori.mr.status as mr_status
import ori.mr.table as mr_table
from ori import cli as ori_cli
from ori.agents.chats import ChatRef
from ori.journal import database
from ori.mr import chats, stacks
from ori.mr.forge.gitlab import GitLab
from ori.mr.inventory import fetch, observation_times
from ori.mr.model import digest
from ori.mr.observations import assess_requests, compact
from ori.mr.review.messages import signature
from ori.mr.review.session import Review
from ori.mr.threads import completion_marker
from ori.project import registry as project_registry
from ori.project.registry import LocalProject
from ori.ui.console import console
from tests.cli.mr_database import journal
from tests.cli.test_mr_github import MESSAGES, VIEWER, Fixture
from tests.cli.test_mr_monitor import FakeGitLab
from tests.cli.test_mr_snapshot import GitLabFixture
from tests.fixture_projects import fixture


def render(groups, *, width, now, color, links):
    stream = io.StringIO()
    stream.isatty = lambda: links
    with redirect_stdout(stream), patch.dict(os.environ, TERM="xterm-256color"):
        if color:
            os.environ.pop("NO_COLOR", None)
        else:
            os.environ["NO_COLOR"] = "1"
        out = console()
        out.width = width
        mr_table.overview(out, groups, now)
    return stream.getvalue()


def labels(output, url):
    # Rich gives each link a terminal-specific identifier.
    plain = re.sub(r"\033\[[0-9;]*m", "", output)
    return re.findall(r"\033\]8;[^;]*;" + re.escape(url) + r"\033\\(.*?)\033\]8;;\033\\", plain)


def thread(tid, author, body, state="open"):
    return dict(id=str(tid), status=state,
                notes=[dict(id=tid, author=dict(id=author), body=body)])


def chat_provider(test):
    provider = Mock()
    provider.url.side_effect = lambda tid: "example://chat/" + tid
    test.enterContext(patch.dict("ori.agents.chats.PROVIDERS", example=provider))
    return provider


class PersonalStatusTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.home / "cache"),
                                     XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home)))
        self.entry = LocalProject(self.home, review="others")
        self.api = GitLabFixture()
        self.item = self.api.discussion_snapshot(1)
        self.version = self.item["version"]
        self.db = self.enterContext(journal())
        self.monitor = Review(self.api, self.db, MESSAGES)
        self.key = self.api.scope, 1, digest(self.version)

    def complete(self):
        plan = dict(required=[], results={}, paths=[])
        self.monitor.state.save(self.item, "reviewed", passes=plan)
        self.db.execute("INSERT INTO followups VALUES (?, ?, ?, '{}', 42)", self.key)
        summary = thread(42, 1, completion_marker(self.version), "comment")
        self.item["discussions"].append(summary)
        return summary

    def summary(self):
        item = compact(self.item)
        data = dict(user_id=self.api.user_id, requests=[item])
        assess_requests(self.monitor.state, data)
        return mr_status.summarize(self.monitor.state, item, self.entry, data, "!1", True)

    def test_only_a_visible_completion_for_the_current_revision_passes(self):
        self.assertEqual(self.summary()["review"]["state"], "pending")
        note = self.complete()["notes"][0]
        self.assertEqual(self.summary()["review"]["state"], "complete")
        self.assertNotIn("state", self.summary()["review"]["thread_checks"])
        note["author"]["id"] = 2
        self.assertEqual(self.summary()["review"]["state"], "pending")
        note["author"]["id"] = 1
        note["body"] = "old summary"
        self.assertEqual(self.summary()["review"]["state"], "pending")
        note["body"] = completion_marker(self.version)
        self.item["version"] = dict(self.version, id="new", head="new")
        self.item["diff"]["created_at"] = "2026-01-01T00:00:00Z"
        row = self.summary()
        self.assertEqual(row["review"]["state"], "pending")
        self.assertIsNone(row["review"]["since"])  # Diff creation is not a queue event.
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
        self.assertEqual(row["approval"], dict(approved=True, open=2))
        self.assertEqual(row["review"]["state"], "complete")
        self.item["discussions"].extend([
            thread(5, 1, signed), thread(6, 1, "Reviewed with LLM Codex · `model`"),
        ])
        row = self.summary()
        self.assertEqual(row["review"]["state"], "pending")
        self.assertEqual(row["review"]["reason"], "threads_changed")
        self.assertEqual(row["review"]["open"], 2)

    def test_queue_clocks_survive_refresh_and_change_with_their_inputs(self):
        api = FakeGitLab()
        item = api.add(1)
        with patch("ori.mr.inventory.time.time", return_value=100):
            first = fetch(api, "app", everyone=True)
        item["ci"] = dict(commit="b", current=True, state="failed", url="ci")
        with patch("ori.mr.inventory.time.time", return_value=200):
            second = fetch(api, "app", everyone=True, previous=first)
        self.assertEqual(second["requests"][0]["observed_since"],
                         dict(revision=100, discussions=100))
        item["version"] = dict(item["version"], id=21, head="next")
        with patch("ori.mr.inventory.time.time", return_value=300):
            third = fetch(api, "app", everyone=True, previous=second)
        self.assertEqual(third["requests"][0]["observed_since"],
                         dict(revision=300, discussions=300))

    def test_diff_and_release_clocks_require_a_matching_observation(self):
        item = dict(draft=False, reason="diff_pending", version=None, target_tip="a",
                    assignment=None)
        for now, tip, start in ((100, "a", 100), (130, "a", 100), (160, "b", 160)):
            previous = item.copy()
            item["target_tip"] = tip
            item["observed_since"] = observation_times(item, previous, now)
            review = mr_status.review_phase(item, True, {}, None, None)
            self.assertEqual((review["waiting_for"], review["since"]), ("diff", start))
        item.update(reason="in_progress", version=dict(id="new"),
                    assignment=dict(current=False, started_at=150))
        review = mr_status.review_phase(item, True, {}, None, None)
        self.assertIsNone(review["since"])
        item["observed_since"] = dict(revision=180)
        review = mr_status.review_phase(item, True, {}, None, None)
        self.assertEqual((review["waiting_for"], review["since"]), ("release", 180))

    def test_changes_to_registered_discussions_need_follow_up(self):
        self.complete()
        self.db.execute("INSERT INTO agent_threads VALUES (?, 1, '5', 5)", (self.api.scope,))
        self.assertEqual(self.summary()["review"]["state"], "pending")
        discussion = thread(5, 1, "Edited root")
        self.item["discussions"].append(discussion)
        seen = self.monitor.observe(self.item)
        self.db.execute("UPDATE followups SET threads=?", (json.dumps(seen),))
        row = self.summary()
        self.assertEqual(row["review"]["outcome"], "findings")
        self.assertEqual(row["review"]["open"], 1)
        discussion["notes"].append(thread(7, 2, "Fixed?")["notes"][0])
        self.assertEqual(self.summary()["review"]["state"], "pending")
        self.assertEqual(self.summary()["rounds"], 1)

    def test_personal_filter_does_not_change_queue_policy_or_claim_ownership(self):
        self.item["author"]["id"] = 1
        self.assertIsNone(self.summary()["review"]["state"])
        plan = dict(worker="one", action="full_review", started_at=100, version=self.version)
        self.db.execute("INSERT INTO claims VALUES (?, 1, 'private', 9999999999, ?)",
                        (self.api.scope, json.dumps(plan)))
        row = self.summary()
        self.assertEqual(row["review"]["state"], "running")
        self.assertEqual(row["review"]["since"], 100)
        self.assertNotIn("private", json.dumps(row))
        self.item["version"] = dict(self.version, id="updated", head="next")
        self.assertNotEqual(self.summary()["review"]["state"], "running")
        self.item["draft"] = True
        self.assertIsNone(self.summary()["review"]["state"])

    def test_reader_refuses_writes_and_does_not_create_locks(self):
        path = database.path("app")
        path.parent.mkdir(parents=True)
        self.complete()
        self.db.commit()
        with closing(sqlite3.connect(path)) as db:
            self.db.backup(db)
        before = path.read_bytes()
        with mr_journal.reader("app") as db:
            monitor = Review(self.api, db, MESSAGES)
            self.assertEqual(monitor.state.reviewed_revisions(1), 1)
            self.assertFalse(monitor.state.lock_dir.exists())
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM followups")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_approval_decisions_on_both_forges(self):
        approval = dict(nodes=[dict(id="gid://gitlab/User/2")])
        self.assertFalse(self.api.approved(dict(self.item, approvals=approval)))
        approval["nodes"].append(dict(id="gid://gitlab/User/1"))
        self.assertTrue(self.api.approved(dict(self.item, approvals=approval)))
        github = Fixture()
        for state, expected in (("APPROVED", True), ("COMMENTED", True),
                                ("CHANGES_REQUESTED", False), ("APPROVED", True),
                                ("DISMISSED", False)):
            index = len(github.reviews)
            github.reviews.append(dict(id=index, node_id=str(index), commit_id="head",
                                       state=state, user=VIEWER, body="", html_url="review"))
            self.assertEqual(github.approved(github.discussion_snapshot(1)), expected)

    def test_project_visibility_filters_before_detail_requests_and_never_fetches_jobs(self):
        config = self.home / "ori-harness/config.toml"
        config.parent.mkdir()
        github = Fixture()
        self.enterContext(patch("ori.mr.forge.bind.GitHub", return_value=github))
        self.enterContext(patch.object(LocalProject, "checkout", return_value=self.home))
        self.enterContext(patch("projects.binding", return_value="driver"))
        self.enterContext(patch("projects.select", return_value=fixture("driver")))
        self.enterContext(patch.object(github, "commit_checks", side_effect=AssertionError))
        self.enterContext(patch.object(github, "merge_checks", side_effect=AssertionError))
        config.write_text(f'[projects.driver]\nrepository = "{self.home}"\nreview = "others"\n')
        with patch.object(github, "feedback", side_effect=AssertionError):
            self.assertFalse(self.invoke()["projects"][0]["merge_requests"])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ori_cli.main(["mr", "review", "status", "--json"]), 0)
        row, = json.loads(out.getvalue())["projects"][0]["merge_requests"]
        self.assertFalse(row["mine"])
        self.assertNotIn("chat", out.getvalue())
        self.assertFalse(self.invoke()["projects"][0]["merge_requests"])
        github.pr["user"] = VIEWER
        refreshed = self.invoke("--refresh")
        self.assertTrue(refreshed["projects"][0]["merge_requests"][0]["mine"])
        self.assertFalse(database.path("driver").exists())
        self.assertFalse(github.writes)
        self.assertEqual(self.invoke("--project", "missing", code=1)["status"], "FAIL")

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ori_cli.main(["mr", "status", "--json", *args]), code)
        return json.loads(out.getvalue())

    def review(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ori_cli.main(["mr", "review", "status", "--json", *args]), code)
        return json.loads(out.getvalue())

    def test_only_the_saved_development_chat_appears_in_status(self):
        github = Fixture()
        github.pr["user"] = VIEWER
        registry = project_registry.Registry(dict(driver=self.entry))
        self.enterContext(patch("ori.mr.inventory.project_registry.load", return_value=registry))
        self.enterContext(patch.object(LocalProject, "checkout", return_value=self.home))
        self.enterContext(patch("projects.binding", return_value="driver"))
        self.enterContext(patch("projects.select", return_value=fixture("driver")))
        self.enterContext(patch("ori.mr.forge.bind.GitHub", return_value=github))
        provider = chat_provider(self)
        provider.names.return_value = {"author": "Patch work"}

        def request():
            return self.invoke()["projects"][0]["merge_requests"][0]

        self.assertIsNone(request()["chat_url"])
        self.assertFalse(database.path("driver").exists())
        other = dict(provider="example", thread_id="review")
        chats.remember("driver", "different account", other, 1)
        chats.remember("driver", github.scope, other, 2)
        self.assertIsNone(request()["chat_url"])
        chats.remember("driver", github.scope, dict(other, thread_id="author"), 1)
        row = request()
        self.assertEqual(row["chat_url"], "example://chat/author")
        self.assertNotIn("chat", row)
        self.assertNotIn("Patch work", json.dumps(row))
        provider.names.assert_not_called()
        result = ori_cli.execute(ori_cli.parse_args(["mr", "status"]))
        wide = render(result["projects"], width=140, now=0, color=False, links=True)
        self.assertIn("↗ Patch work", wide)
        provider.names.assert_called_once_with({"author"})
        database.path("driver").write_bytes(b"not a database")
        failed, = self.invoke(code=2)["projects"]
        self.assertFalse(failed["merge_requests"])
        self.assertIn("cannot read project journal", failed["errors"][0])

    def test_leaving_draft_reorders_requests_but_keeps_registry_order(self):
        driver = Fixture()
        driver.pr["draft"] = True
        app = FakeGitLab()
        first = app.add(1, draft=True, author={"id": 1})
        app.add(2, draft=True, author={"id": 1})
        clients = dict(driver=driver, app=app)
        registry = project_registry.Registry(dict(driver=self.entry, app=self.entry))

        def collect(entries, **kwargs):
            for name in entries:
                data = fetch(clients[name], name, everyone=True)
                yield name, (self.home, fixture(name), data), None

        with (patch("ori.mr.inventory.project_registry.load", return_value=registry),
              patch("ori.mr.inventory.collect", collect)):
            for draft, order in ((True, [2, 1]), (False, [1, 2])):
                first["draft"] = draft
                groups = self.invoke()["projects"]
                self.assertEqual([g["name"] for g in groups], ["driver", "app"])
                self.assertEqual([r["iid"] for r in groups[1]["merge_requests"]], order)

    def test_sync_reports_errors_for_requests_outside_the_personal_view(self):
        entry = LocalProject(self.home, review="others")
        registry = project_registry.Registry(dict(driver=entry))
        with (patch("ori.mr.inventory.project_registry.load", return_value=registry),
              patch.object(LocalProject, "checkout", return_value=self.home),
              patch("projects.binding", return_value="driver"),
              patch("projects.select", return_value=fixture("driver")),
              patch("ori.mr.forge.bind.GitHub", return_value=Fixture()) as client,
              patch.object(Fixture, "feedback", side_effect=ValueError("incomplete page")),
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(ori_cli.main(["mr", "sync", "--json"]), 2)
            result = json.loads(out.getvalue())
            self.assertEqual(result["status"], "INCOMPLETE")
            self.assertIn("incomplete page", result["projects"][0]["errors"][0])
            self.assertEqual(result["projects"][0]["observed"], 1)
            self.assertFalse(self.invoke()["projects"][0]["merge_requests"])
            client.assert_called_once()

    def test_partial_failures_keep_the_request_and_other_projects(self):
        registry = project_registry.Registry(dict(app=self.entry, driver=self.entry))
        github = Fixture()
        github.pr["user"] = VIEWER
        with (patch("ori.mr.inventory.project_registry.load", return_value=registry),
              patch.object(LocalProject, "checkout", return_value=self.home),
              patch("projects.binding", return_value="driver"),
              patch("projects.select", return_value=fixture("driver")),
              patch("ori.mr.forge.bind.GitHub", return_value=github),
              patch.object(github, "feedback",
                           side_effect=ValueError("incomplete page"))):
            result = self.invoke(code=2)
        self.assertEqual(result["status"], "INCOMPLETE")
        app, driver = result["projects"]
        self.assertEqual([app["name"], driver["name"]], ["app", "driver"])
        self.assertIn("expected", app["errors"][0])
        self.assertIn("incomplete page", driver["errors"][0])
        self.assertEqual(driver["merge_requests"][0]["review"]["state"], "error")
        self.assertEqual(driver["merge_requests"][0]["rebase"]["state"], "unknown")

    def test_rebase_follows_the_stack_even_with_passing_checks_and_review(self):
        self.complete()
        parent = self.item
        parent["author"]["id"] = 1
        parent["target_tip"] = self.version["base"]
        parent["ci"] = dict(commit="head", state="passed", current=True, url="pipeline")
        child = dict(parent, iid=2, target_tip="head", ci=None, discussions=[],
                     version=dict(self.version, id="child", head="leaf", base="head",
                                  source_branch="leaf", target_branch="topic",
                                  target_repository=self.version["source_repository"]))

        def rows():
            data = dict(scope=self.api.scope, user_id=1, requests=[
                dict(compact(item), approved=True, reference=f"!{item['iid']}")
                for item in (parent, child)
            ])
            group = dict(errors=[])
            view = mr_status.View(reviews=False)
            mr_status.fill(group, self.monitor.state, data, self.entry, fixture("app"), view, {})
            return group["merge_requests"]

        self.assertEqual(rows()[0]["rebase"]["state"], "current")
        parent["target_tip"] = "advanced"
        root, leaf = rows()
        self.assertEqual(root["rebase"]["state"], "direct")
        self.assertEqual(root["target_tip"], "advanced")
        self.assertEqual(root["ci"]["state"], "passed")
        self.assertEqual(root["review"]["state"], "complete")
        self.assertEqual(leaf["parent"], 1)
        self.assertEqual(leaf["rebase"], dict(state="inherited", ancestor=1))
        self.assertIsNone(leaf["ci"])
        child["target_tip"] = "new-parent"
        self.assertEqual(rows()[1]["rebase"]["state"], "direct")
        child["version"] = None
        self.assertEqual(next(r for r in rows() if r["iid"] == 2)["rebase"]["state"], "unknown")

    def test_failed_discussions_keep_a_safe_reason_until_refresh(self):
        registry = project_registry.Registry(dict(app=self.entry))
        live = object.__new__(GitLab)
        live.repo, live.host, live.mrs = self.home, self.api.host, self.api.mrs
        failed = subprocess.CalledProcessError(
            1, ["glab"], output=b"private partial page", stderr=b"glab: private (HTTP 503)",
        )
        with (patch("ori.mr.inventory.project_registry.load", return_value=registry),
              patch.object(LocalProject, "checkout", return_value=self.home),
              patch("projects.binding", return_value="app"),
              patch("projects.select", return_value=fixture("app")),
              patch("ori.mr.forge.bind.GitLab", return_value=self.api),
              patch.object(self.api, "discussions", live.discussions),
              patch("ori.mr.forge.reads.time.sleep") as delay,
              patch("ori.mr.forge.gitlab.subprocess.check_output",
                    side_effect=[failed, failed, b""]) as cli):
            result = self.review("--refresh", code=2)
            self.assertEqual(result["status"], "INCOMPLETE")
            cached = self.review(code=2)
            self.assertEqual(cli.call_count, 2)
            delay.assert_called_once()
            self.assertNotIn("private", json.dumps(cached))
            project, = cached["projects"]
            self.assertIn("HTTP 503", project["errors"][0])
            self.assertIn("discussions", project["errors"][0])
            self.assertEqual(project["merge_requests"][0]["review"]["state"], "error")
            self.assertEqual(project["merge_requests"][0]["created_at"], 1767225600)
            current = self.review("--refresh")
            self.assertEqual(current["status"], "PASS")
            self.assertFalse(current["projects"][0]["errors"])
            self.assertEqual(cli.call_count, 3)

    def test_missing_approval_does_not_hide_thread_counts(self):
        with patch.object(self.api, "approved", side_effect=ValueError("not available")):
            data = fetch(self.api, "app", everyone=True)
        item, = data["requests"]
        assess_requests(self.monitor.state, data)
        row = mr_status.summarize(self.monitor.state, item, self.entry, data,
                                  "!1", item["approved"])
        self.assertIn("approvals", item["warning"])
        self.assertIsNone(row["approval"]["approved"])
        self.assertEqual(row["review"]["open"], 0)

    def test_cyclic_or_ambiguous_stacks_never_drop_rows(self):
        def row(iid, source, target):
            return dict(iid=iid, version=dict(self.version, source_repository="same",
                                             target_repository="same", source_branch=source,
                                             target_branch=target))

        rows = stacks.stack([row(1, "a", "b"), row(2, "b", "a")])
        self.assertEqual([r["parent"] for r in rows], [None, 1])
        rows = stacks.stack([row(1, "a", "b"), row(2, "b", "c"), row(3, "b", "d")])
        self.assertTrue(all(r["parent"] is None for r in rows))

    def test_stacks_respect_repository_identity_and_render_links_only_in_terminals(self):
        self.complete()
        row = self.summary()
        row.update(mine=True, action="merge", autofix=idle(), title="Fix\ncontrol\033",
                   web_url="https://example.org/1")
        child = dict(row, iid=2, reference="!2", mine=False, web_url="https://example.org/2",
                     version=dict(self.version, source_branch="leaf", target_branch="topic",
                                  target_repository=self.version["source_repository"]))
        fork = dict(child, iid=3, reference="!3", web_url="https://example.org/3",
                    version=dict(child["version"], target_repository="fork"))
        rows = stacks.stack([child, row, fork])
        self.assertEqual([(r["iid"], r["parent"]) for r in rows], [(1, None), (2, 1), (3, None)])
        group = dict(name="app", errors=[], merge_requests=rows, forge="gitlab")
        plain = render([group], width=80, now=0, color=False, links=False)
        self.assertNotIn("★", plain)
        self.assertIn("└─2", plain)
        self.assertNotIn("\033", plain)
        rich = render([group], width=80, now=0, color=True, links=True)
        for iid in (1, 2, 3):
            self.assertEqual(labels(rich, f"https://example.org/{iid}"), [str(iid)])
        self.assertIn("\033[32m", rich)
        self.assertNotIn("control\033", rich)


def idle():
    return dict(selected=False, enabled=False, state=None, result=None, chat_url=None,
                last_error=None, since=None,
                waiting_for=None)


class StatusOrderTest(unittest.TestCase):
    def row(self, iid, state, *, approved=False, opened=0, since=None, target="main"):
        return dict(iid=iid, reference=f"!{iid}", mine=False, title=f"Change {iid}", parent=None,
                    version=dict(head="a12345678b", source_repository="repo",
                                 source_branch=str(iid),
                                 target_repository="repo", target_branch=target),
                    review=dict(state=None if state == "draft" else state, since=since,
                                step=None, waiting_for=None, open=0, interruptions={},
                                outcome="clean" if state == "complete" else state,
                                file_interruptions=1, thread_checks=None, action="full_review",
                                last_error=None),
                    approval=dict(approved=approved, open=opened), draft=state == "draft",
                    autofix=idle(), action=None, rebase=dict(state="current"),
                    rounds=1, web_url=f"https://example.org/{iid}")

    def group(self, name, *rows):
        return dict(name=name, errors=[], merge_requests=list(rows))

    def test_draft_marker_and_approval_are_independent_of_discussions(self):
        for approved, expected in ((True, "✓"), (False, "◷"), (None, "?")):
            row = self.row(1, "complete", approved=approved, opened=2)
            self.assertEqual(mr_table.approval_label(row).plain, expected + " ● 2")
            self.assertEqual(mr_status.action(row), "reply")
        for title in ("Fix", "Draft: Fix"):
            draft = dict(self.row(1, "draft", opened=2), title=title)
            self.assertEqual(mr_table.approval_label(draft).plain, "● 2")
            self.assertIsNone(mr_status.action(draft))
            output = render([self.group("app", draft)], width=160, now=0, color=False, links=False)
            self.assertEqual(output.count("Draft"), 1)
            self.assertIn("Draft: Fix", output)

    def test_only_pending_retries_contribute_to_grouped_reasons(self):
        rows = [self.row(i, state) for i, state in enumerate(
            ("pending", "running", "pending", "waiting", "pending"), 1)]
        for row in rows:
            row["review"].update(last_error="forge_error", roles=[], failed=1)
            row.update(created_at=None, author=dict(id=1))
        rows[3]["review"]["waiting_for"] = "autofix"
        groups = [self.group("app", *rows[:3]), self.group("lib", *rows[3:])]
        out = console()
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=100, projects=groups, last_round=None))
        self.assertNotIn("Last error", result.get())
        self.assertEqual(result.get().count("forge_error"), 1)
        self.assertIn("forge_error  app !1 !3 · lib !5", result.get())
        self.assertNotIn("Retries", render(groups, width=160, now=0, color=False, links=False))

    def test_diff_readiness_and_missing_source_are_distinct(self):
        item = dict(draft=False, reason="diff_pending", version=None, assignment=None)
        missing = mr_status.review_phase(item, True, {}, None, None)
        self.assertEqual(missing["state"], "error")
        item["target_tip"] = "known"
        pending = mr_status.review_phase(item, True, {}, None, None)
        self.assertEqual((pending["state"], pending["waiting_for"]), ("waiting", "diff"))

    def test_automatic_retries_need_no_inspection(self):
        row = dict(self.row(1, "pending"), ci=None, synthetic_ci=None)
        row["review"].update(attempts=3, last_error="start_timeout")
        self.assertIsNone(mr_status.action(row))
        row["review"]["last_error"] = "launch_timeout"
        self.assertIsNone(mr_status.action(row))
        row["review"].update(state="complete", open=1)
        row["autofix"].update(state="pending", last_error="start_timeout")
        self.assertIsNone(mr_status.action(row))
        row["autofix"]["last_error"] = "system_error"
        self.assertIsNone(mr_status.action(row))
        row["autofix"].update(state="error", last_error="start_timeout")
        self.assertEqual(mr_status.action(row), "inspect")
        row["approval"]["open"] = 1
        self.assertEqual(mr_status.action(row), "reply")

    def test_repeated_review_interruptions_leave_independent_actions_visible(self):
        row = dict(self.row(1, "pending"), ci=None, synthetic_ci=None)
        row["autofix"]["result"] = "no_changes"
        for attempts in (1, 19, 100):
            row["review"].update(attempts=attempts, last_error="cyber_policy")
            self.assertIsNone(mr_status.action(row))
        row["autofix"]["state"] = "running"
        self.assertIsNone(mr_status.action(row))
        row["autofix"].update(state="pending", last_error="system_error")
        self.assertIsNone(mr_status.action(row))
        row["ci"] = dict(current=True, state="failed", commit="head", url="ci")
        self.assertIsNone(mr_status.action(row))
        row["approval"]["open"] = 1
        self.assertEqual(mr_status.action(row), "reply")

    def test_rebase_and_failed_checks_prevent_merge_without_requesting_manual_work(self):
        row = dict(self.row(1, "complete", approved=True), ci=None, synthetic_ci=None)
        failed = dict(current=True, state="failed", commit="head", url="ci")
        for signal in (dict(rebase=dict(state="direct")), dict(ci=failed),
                       dict(synthetic_ci=failed)):
            pending = dict(row, **signal, autofix=dict(idle(), state="pending"))
            self.assertIsNone(mr_status.action(pending))
            running = dict(row, **signal, autofix=dict(idle(), state="running"))
            self.assertIsNone(mr_status.action(running))

    def test_pending_autofix_retry_defers_merge_advice(self):
        row = dict(self.row(1, "complete", approved=True), ci=None, synthetic_ci=None)
        self.assertEqual(mr_status.action(row), "merge")
        row["autofix"].update(state="pending", last_error="forge_error")
        self.assertIsNone(mr_status.action(row))

    def test_inherited_rebase_defers_merge_and_keeps_independent_findings_visible(self):
        row = dict(self.row(3, "complete", approved=True), ci=None, synthetic_ci=None,
                   rebase=dict(state="inherited", ancestor=1))
        self.assertIsNone(mr_status.action(row))
        row["review"]["open"] = 1
        self.assertEqual(mr_status.action(row), "fix")

    def test_action_distinguishes_manual_work_checks_and_approval(self):
        row = dict(self.row(1, "complete"), ci=None, synthetic_ci=None)
        failed = dict(current=True, state="failed", commit="head", url="ci")
        self.assertIsNone(mr_status.action(row))
        self.assertEqual(mr_status.action(dict(row, rebase=dict(state="direct"))), "rebase")
        self.assertEqual(mr_status.action(dict(row, ci=failed)), "fix")
        self.assertEqual(mr_status.action(dict(row, synthetic_ci=failed)), "fix")
        for checks in (dict(ci=dict(failed, current=False)), dict(ci=dict(failed, state="pending")),
                       dict(synthetic_ci=dict(failed, state="running"))):
            self.assertIsNone(mr_status.action(dict(row, **checks)))
        row["approval"]["approved"] = None
        self.assertEqual(mr_status.action(row), "inspect")
        for agent, step in ((None, "review"), ("running", None),
                            ("complete", "fix"), ("partial", "inspect")):
            row["review"]["open"] = int(agent == "complete")
            row["review"]["state"] = agent
            self.assertEqual(mr_status.action(row), step)

    def test_action_colors_and_plain_labels(self):
        steps = {"reply": ("33", "Reply"), "merge": ("32", "Merge"),
                 "review": ("33", "Review"), None: ("2", "—")}
        rows = [dict(self.row(i, "complete"), action=step) for i, step in enumerate(steps)]
        groups = [self.group("app", *rows)]
        rich = render(groups, width=120, now=0, color=True, links=True)
        plain = render(groups, width=80, now=0, color=False, links=False)
        for code, label in steps.values():
            self.assertRegex(rich, rf"\x1b\[{code}m{label} *\x1b\[0m")
            self.assertIn(label, plain)
        self.assertNotIn("\033", plain)

    def test_complete_with_open_findings_never_suggests_merge(self):
        row = dict(self.row(1, "complete", approved=True), ci=None, synthetic_ci=None)
        row["review"]["open"] = 1
        self.assertEqual(mr_status.action(row), "fix")
        row["review"]["open"] = 0
        self.assertEqual(mr_status.action(row), "merge")

    def test_findings_have_one_dot_and_count_towards_completed_reviews(self):
        row = self.row(1, "complete", approved=True)
        row["review"]["open"] = 3
        cell = mr_table.review_cell(row["review"], 0).render().plain
        self.assertEqual(" ".join(cell.split()), "✓ Complete ● 3")
        group = self.group("app", row, self.row(2, "complete"), self.row(3, "partial"))
        self.assertEqual(mr_table.review_counts([group]).plain,
                         "Complete 2 · Partial 1 · Total 3")

    def test_role_marks_distinguish_retries_from_exhaustion(self):
        check = dict(role="kernel", complete=False, running=False, interrupted=True)
        for state, label, style in [
            ({}, "✗", "warning"), (dict(running=True), "↻", "running"),
            (dict(waived=True), "✗", "blocked"),
            (dict(complete=True), "✓", "ready"),
        ]:
            with self.subTest(label=label):
                mark = mr_table.role_mark(check | state)
                self.assertEqual((mark.plain, mark.style), (label, style))

    def test_review_colors_and_packed_checks_include_threads(self):
        self.assertEqual([mr_table.open_count(n).style for n in (None, 0, 7)],
                         ["muted", "ready", "warning"])
        row = dict(self.row(1, "pending"), created_at=None, author=dict(id=1, username="alice"))
        row["review"].update(step="threads", started_at=None, attempts=9, failed=5,
                            last_error="cyber_policy", interruptions={"threads": 2},
                            thread_checks=dict(state="pending"), roles=[
            dict(role="threads", complete=False, running=False, interrupted=True),
            dict(role="kernel", complete=True),
        ])
        label = mr_table.status_label(row["review"])
        self.assertEqual((label.plain, label.style), ("◷ Pending", "waiting"))
        out = console()
        out.width = 80
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=100, projects=[self.group("app", row)],
                                       last_round=None))
        self.assertIn("!1 ◷ Pending 0 1/6 ——✓·", " ".join(result.get().split()))
        self.assertIn("cyber_policy", result.get())
        self.assertLessEqual(max(map(len, result.get().splitlines())), 80)

        out.width = 160
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=100, projects=[self.group("app", row)],
                                       last_round=None))
        self.assertIn("!1 — ◷ Pending 0 1/6 — — ✓ ·", " ".join(result.get().split()))
        self.assertNotIn("2/3", result.get())

    def test_failed_rounds_use_the_shared_limit_and_wait_for_reconciliation(self):
        review = dict(roles=[dict(role="kernel")], waiting_for=None)
        for n, style in [(0, "ready"), (1, "warning"), (5, "warning"), (6, "blocked")]:
            cell = mr_table.file_interruptions(dict(review, file_interruptions=n))
            self.assertEqual((cell.plain, cell.style), (f"{n}/6", style))
        review.update(file_interruptions=6, waiting_for="dispatcher")
        self.assertEqual(mr_table.file_interruptions(review).plain, "…")

    def test_thread_mark_combines_replicas_and_waits_for_final_coverage(self):
        item = dict(missing_agent_threads=[],
                    discussions=[dict(id="a", status="open", agent_created=True)])
        budget = dict(files=6, threads={"a": 3})
        checks = dict(total=1, verified=0, exhausted=["a"])
        slots = [dict(role="threads1", complete=True, running=False, waived=False),
                 dict(role="threads2", complete=False, running=True, waived=False)]
        review = dict(state="running", roles=slots, thread_checks=checks)

        def check(state, symbol, style):
            checks["state"] = mr_status.thread_check_state(item, review, budget)
            self.assertEqual(checks["state"], state)
            mark = list(mr_table.role_marks(review))[-1]
            self.assertEqual((mark.plain, mark.style), (symbol, style))

        check("running", "↻", "running")
        slots[1].update(running=False, interrupted=True)
        check("pending", "·", "muted")
        slots[1].update(waived=True)
        check("partial", "!", "partial")
        review.update(state="partial")
        check("failed", "✗", "blocked")
        checks.update(verified=1, exhausted=[])
        check("complete", "✓", "ready")
        review.update(current=False)
        check(None, "—", "muted")

    def test_thread_summary_uses_one_mark_in_wide_and_compact_tables(self):
        row = dict(self.row(1, "partial"), created_at=None, author=dict(id=1, username="alice"))
        review = row["review"]
        threads = dict(role="threads", complete=True, partial=True)
        review.update(thread_checks=dict(state="partial", verified=2, total=5),
                      roles=[dict(role="code", complete=True), threads],
                      interruptions={"code": 1, "threads": 1})
        out = console()
        for width, checks in ((80, "✓——!"), (140, "✓ — — !")):
            out.width = width
            with out.capture() as result:
                mr_table.reviews(out, dict(observed_at=100, projects=[self.group("app", row)],
                                           last_round=None))
            self.assertIn(f"! Partial 0 1/6 {checks}", " ".join(result.get().split()))
            self.assertLessEqual(max(map(len, result.get().splitlines())), width)
            self.assertNotIn("2/5", result.get())
        review["thread_checks"]["state"] = "running"
        self.assertEqual(list(mr_table.role_marks(review))[-1].plain, "↻")

    def test_dispatch_summary_separates_global_slots_from_visible_findings(self):
        row = dict(self.row(1, "complete"), created_at=None, author=dict(id=1))
        row["review"].update(open=12, roles=[], last_error=None)
        out = console()
        out.width = 120
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=180, projects=[self.group("app", row)],
                                       last_round=dict(id=7, created=60, status="PASS",
                                                       waiting_tasks=0),
                                       active_workers=2, finished_workers=0, limits=dict(total=5)))
        self.assertIn("Dispatch #7 · 2m ago · PASS · Worker slots 2/5 · Open findings 12",
                      result.get())

    def test_both_totals_distinguish_unknown_counts_from_zero(self):
        known = dict(self.row(1, "complete"), created_at=None, author=dict(id=1))
        known["review"].update(roles=[], open=12)
        stale = dict(self.row(2, "waiting"), created_at=None, author=dict(id=1))
        stale["review"].update(roles=[], open=None, waiting_for="sync", threads_syncing=True)
        groups = [self.group("app", known, stale)]
        expected = "Open findings 12 known · 1 request unknown"
        self.assertIn(expected, render(groups, width=180, now=180, color=False, links=False))
        out = console()
        out.width = 180
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=180, projects=groups,
                                       last_round=dict(id=8, created=60, status="DISPATCHING",
                                                       waiting_tasks=4),
                                       active_workers=7, finished_workers=3,
                                       oldest_finished_at=120, limits=dict(total=10)))
        self.assertIn(expected, result.get())
        self.assertIn("Worker slots 7/10 (3 awaiting release, oldest 1m)", result.get())
        self.assertIn("Waiting on dependencies 4", result.get())

    def test_every_review_counts_once_including_waiting_and_unavailable(self):
        states = ["running"] * 5
        states += ["pending"] * 4 + ["complete"] * 7 + ["waiting"]
        group = self.group("app", *(self.row(i, s) for i, s in enumerate(states)))
        self.assertEqual(mr_table.review_counts([group]).plain,
                         "Pending 4 · Running 5 · Waiting 1 · Complete 7 · Total 17")
        states = ["pending", "waiting", None, "error"]
        group = self.group("lib", *(self.row(i, s) for i, s in enumerate(states)))
        self.assertEqual(mr_table.review_counts([group]).plain,
                         "Pending 1 · Waiting 1 · Error 1 · — 1 · Total 4")
        self.assertEqual(mr_table.review_counts([]).plain, "Total 0")

    def test_review_columns_show_accepted_pending_and_unassigned_roles(self):
        row = dict(self.row(1, "running"), created_at=None, author=dict(id=1, username="alice"))
        row["review"].update(step="full", started_at=None, attempts=1, failed=0)
        row["review"].update(last_error=None, roles=[
            dict(role="tests", complete=True), dict(role="code", complete=True),
            dict(role="kernel", complete=False, running=False, interrupted=False),
        ])
        out = console()
        out.width = 132
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=100, projects=[self.group("app", row)],
                                       last_round=None))
        self.assertRegex(result.get(), r"Code\s+Tests\s+Kernel\s+Threads")
        self.assertRegex(result.get(), r"Running\s+0\s+1/6\s+✓\s+✓\s+·\s+—")
        agent = dict(roles=[dict(role="kernel", complete=True)],
                     thread_checks=dict(state="pending"))
        self.assertEqual("".join(m.plain for m in mr_table.role_marks(agent)), "——✓·")
        agent.update(current=False, thread_checks=dict(state=None))
        self.assertEqual("".join(m.plain for m in mr_table.role_marks(agent)), "————")

    def test_code_mark_waits_for_both_reviewer_slots(self):
        second = dict(role="code2", complete=False, running=True)
        agent = dict(roles=[dict(role="code", complete=True), second])
        self.assertEqual(next(mr_table.role_marks(agent)).style, "running")
        second.update(running=False, interrupted=True)
        self.assertEqual(next(mr_table.role_marks(agent)).style, "warning")
        second.update(complete=True, interrupted=False)
        self.assertEqual(next(mr_table.role_marks(agent)).style, "ready")

    def test_retry_shows_open_count_and_warning_only_on_stopped_roles(self):
        row = dict(self.row(1, "pending"), created_at=None, author=dict(id=1, username="alice"))
        row["review"].update(started_at=None, attempts=4, failed=4, last_error="cyber_policy",
                            open=8, thread_checks=dict(state="pending"),
                            roles=[dict(role=r, complete=False, running=False, interrupted=True)
                                   for r in ("threads", "kernel")])
        self.assertEqual(mr_table.status_label(row["review"]).style, "waiting")
        marks = list(mr_table.role_marks(row["review"]))
        self.assertEqual([m.style for m in marks[-2:]], ["warning", "muted"])
        out = console()
        out.width = 160
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=100, projects=[self.group("app", row)],
                                       last_round=None))
        rendered = " ".join(result.get().split())
        self.assertIn("MR Age Status Open Failed Code Tests Kernel Threads", rendered)
        self.assertNotIn("Failed/Done", rendered)
        self.assertNotIn("Step", rendered)
        self.assertNotIn("4/1", rendered)
        self.assertIn("!1 — ◷ Pending 8 1/6 — — ✗ ·", rendered)

    def test_partial_review_has_a_distinct_style_and_separate_open_count(self):
        row = dict(self.row(1, "partial"), created_at=None, author=dict(id=1, username="alice"))
        row["review"].update(started_at=None, attempts=1, failed=0, last_error=None,
                            open=1, roles=[dict(role="kernel", complete=True, partial=True)])
        self.assertEqual(mr_table.review_cell(row["review"], 100).render().plain, "! Partial ● 1")
        out = console()
        out.width = 160
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=100, projects=[self.group("app", row)],
                                       last_round=None))
        self.assertIn("!1 — ! Partial 1 1/6 — — ! —", " ".join(result.get().split()))

    def test_request_age_is_independent_of_review_and_claim_times(self):
        now = 2000000
        row = dict(self.row(1, "running", since=now - 180), created_at=now - 12 * 86400,
                   author=dict(id=1, username="alice"))
        reason = "cyber_policy"
        row["review"].update(step="update", started_at=now - 1200, roles=[], attempts=2, failed=1,
                            last_error=reason)
        groups = [self.group("app", row)]
        personal = render(groups, width=120, now=now, color=False, links=False)
        self.assertIn("↻ Running 3m", personal)
        self.assertNotIn("12d", personal)
        out = console()
        out.width = 200
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=now, projects=groups, last_round=None))
        self.assertIn("!1 12d ↻ Running 3m 0 1/6 — — — —",
                      " ".join(result.get().split()))
        row["version"]["base"] = "base"
        row.update(history=[], head_changes=dict(total=1, without_completion=1))
        row["review"].update(action="full_review", reason="in_progress", file_interruptions=6,
                             thread_checks=dict(total=0, verified=0, failures={"a": 3},
                                                exhausted=[]))
        with out.capture() as result:
            mr_table.details(out, dict(observed_at=now, projects=groups, reviews=True))
        self.assertIn("File interruptions  6/6", result.get())
        self.assertIn("a · interruptions 3", result.get())
        self.assertNotIn("Threads verified", result.get())
        self.assertIn("Age 12d", result.get())
        self.assertIn("Step  Update", result.get())
        self.assertIn("Reviewed revisions  1", result.get())
        self.assertIn("Recorded review attempts  2", result.get())
        self.assertIn("Interrupted attempts  1", result.get())
        self.assertIn("Dispatched HEAD changes  1 · 1 without a completed review", result.get())
        self.assertIn("HEAD  a12345678b", result.get())
        self.assertRegex(result.get(), r"Started  .* · 20m")
        self.assertEqual(row["review"]["last_error"], reason)

        row["review"].update(roles=[dict(role="threads", complete=True, running=False,
                                         interrupted=False, waived=True, issued_at=now - 10,
                                         recorded_at=None)],
                             thread_checks=dict(total=1, verified=1, failures={}, exhausted=[]))
        with out.capture() as result:
            mr_table.details(out, dict(observed_at=now, projects=groups, reviews=True))
        self.assertIn("Done", result.get())
        self.assertNotIn("Exhausted", result.get())

    def test_review_clocks_align_inside_status_across_projects(self):
        complete = self.row(1, "complete", since=1)
        partial = self.row(2, "partial", since=181)
        running = self.row(3, "running", since=541)
        running["review"]["step"] = "full"
        waiting = self.row(4, "waiting", since=301)
        waiting["review"]["waiting_for"] = "autofix"
        for row in (complete, partial, running, waiting):
            row.update(created_at=None, author=dict(id=1, username="alice"))
            row["review"].update(failed=0, last_error=None, roles=[])
        groups = [self.group("app", complete, partial), self.group("lib", running, waiting)]
        out = console()
        for width, checks in ((80, "Checks"), (110, "Code"), (160, "Code")):
            out.width = width
            with out.capture() as result:
                mr_table.reviews(out, dict(observed_at=601, projects=groups, last_round=None))
            output = result.get()
            self.assertNotIn("In state", output)
            header = next(line for line in output.splitlines() if "Status" in line)
            self.assertIn(f"Status Open Failed {checks}", " ".join(header.split()))
            status = slice(header.index("Status"), header.index("Open"))
            cells = [line[status].rstrip() for line in output.splitlines() if "!" in line]
            self.assertEqual([" ".join(cell.split()) for cell in cells],
                             ["✓ Complete 10m", "! Partial 7m", "↻ Running 1m", "… Autofix 5m"])
            self.assertEqual(len({len(cell) for cell in cells}), 1)

    def test_personal_clocks_and_findings_do_not_depend_on_terminal_width(self):
        for state, label in [("draft", "—"), (None, "—"), ("complete", "✓ Complete"),
                             ("partial", "! Partial"), ("pending", "◷ Pending 4m")]:
            row = self.row(1, state, since=1)
            self.assertEqual(mr_table.review_cell(row["review"], 241).render().plain, label)
        row = self.row(482, "running", since=1)
        row["review"].update(step="full", open=7)
        row["autofix"].update(state="waiting", waiting_for="review", since=121)
        groups = [self.group("scst", row)]
        for width in (80, 110, 180):
            plain = render(groups, width=width, now=241, color=False, links=False)
            self.assertIn("↻ Running 4m ● 7", plain)
            self.assertIn("… Review 2m", plain)
            self.assertEqual(plain.count("4m"), 1)
        rich = render(groups, width=180, now=241, color=True, links=True)
        self.assertIn("\033[1;34m↻ Running\033[0m", rich)
        self.assertIn("\033[2m 4m\033[0m", rich)
        self.assertIn("\033[33m ● 7", rich)
        self.assertIn("\033[36m… Review\033[0m", rich)

    def test_review_clocks_and_findings_align_across_projects(self):
        threads = self.row(481, "pending", since=1)
        threads["review"].update(step="threads", interruptions={"threads": 2}, open=3)
        full = self.row(445, "pending", since=181)
        full["review"].update(step="full", open=4)
        waiting = self.row(482, "waiting")
        waiting["review"].update(waiting_for="autofix", open=12)
        groups = [self.group("app", threads, full), self.group("scst", waiting)]
        for width in (110, 180):
            output = render(groups, width=width, now=601, color=False, links=False)
            first, second, third = [line for line in output.splitlines() if "●" in line]
            self.assertEqual(first.index("10m") + 1, second.index("7m"))
            self.assertEqual(first.index("●  3"), second.index("●  4"))
            self.assertEqual(first.index("●"), third.index("● 12"))
            self.assertIn("… Autofix", third)
            self.assertLessEqual(max(map(len, output.splitlines())), width)

    def test_autofix_selection_is_visible_without_an_attempt_and_after_revocation(self):
        row = self.row(1, "complete")
        for selected, enabled, mode in ((False, False, "Off"), (True, True, "On"),
                                        (True, False, "Paused")):
            row["autofix"].update(selected=selected, enabled=enabled)
            self.assertEqual(mr_table.fix_cell(row, 0).render().plain, mode)
        row["autofix"].update(selected=False, state="published")
        self.assertEqual(mr_table.fix_cell(row, 0).render().plain, "Off · ✓ Published")

    def test_autofix_clocks_align_across_projects_and_keep_the_worker_link(self):
        url = "codex://threads/worker"
        running, published, waiting = [self.row(i, "complete") for i in (1, 2, 3)]
        running["autofix"].update(state="running", since=181, chat_url=url,
                                  selected=True, enabled=True)
        published["autofix"].update(state="published", since=1)
        waiting["autofix"].update(state="waiting", waiting_for="review", since=1)
        groups = [self.group("app", running), self.group("lib", published, waiting)]
        for width in (110, 180):
            output = render(groups, width=width, now=601, color=False, links=False)
            first, second, third = [line for line in output.splitlines() if "Change" in line]
            self.assertEqual(first.index("7m"), second.index("10m") + 1)
            self.assertIn("… Review", third)
            self.assertEqual(second.index("10m"), third.index("10m"))
        rich = render(groups, width=180, now=601, color=True, links=True)
        self.assertRegex("".join(labels(rich, url)), r"^↻ Running +7m$")

    def test_unknown_wait_start_never_uses_the_running_author_clock(self):
        row = dict(self.row(483, "waiting"), created_at=None,
                   author=dict(id=1, username="alice"))
        row["review"].update(waiting_for="autofix", open=1, attempts=3, failed=3,
                            roles=[], last_error="cyber_policy")
        row["autofix"].update(state="running", since=781)
        groups = [self.group("app", row)]
        personal = render(groups, width=180, now=1021, color=False, links=False)
        self.assertIn("… Autofix ● 1", personal)
        self.assertIn("↻ Running 4m", personal)
        out = console()
        out.width = 180
        with out.capture() as result:
            mr_table.reviews(out, dict(observed_at=1021, projects=groups, last_round=None))
        self.assertIn("!483 — … Autofix 1 1/6 — — — —",
                      " ".join(result.get().split()))

    def test_autofix_waits_show_the_native_parent_and_keep_the_worker_link(self):
        url = "codex://threads/worker"
        for prefix in ("#", "!"):
            row = dict(self.row(483, "complete"), reference=prefix + "483")
            row["autofix"].update(state="waiting", waiting_for=prefix + "482",
                                  selected=True, enabled=True,
                                  since=1, chat_url=url)
            groups = [self.group("app", row)]
            term = render(groups, width=150, now=241, color=False, links=True)
            self.assertEqual("".join(labels(term, url)), f"… {prefix}482 4m")
        row["autofix"].update(state="published")
        self.assertEqual(mr_table.fix_cell(row, 241).render().plain, "✓ Published 4m")

    def test_rebase_names_the_ancestor_while_autofix_waits_for_the_immediate_parent(self):
        for prefix in ("#", "!"):
            row = dict(self.row(123458, "complete"), reference=prefix + "123458",
                       rebase=dict(state="inherited", ancestor=123456))
            row["autofix"].update(state="waiting", waiting_for=prefix + "123457")
            for width in (50, 80, 140):
                output = render([self.group("app", row)], width=width, now=0,
                                color=False, links=False)
                self.assertIn(f"↑ {prefix}123456", output)
                self.assertIn(f"… {prefix}123457", output)
                self.assertLessEqual(max(map(len, output.splitlines())), width)

    def test_ci_links_and_rebase_labels_keep_unknown_and_absent_results_distinct(self):
        url = "https://example.org/pipeline"
        success = dict(state="passed", current=True, url=url)
        merge = dict(state="failed", current=False, url=url + "/merge")
        rows = [
            dict(self.row(1, "complete"), ci=success, synthetic_ci=merge,
                 rebase=dict(state="direct")),
            dict(self.row(2, "complete"), ci=dict(success, current=False)),
            dict(self.row(3, "pending"), ci=None),
            dict(self.row(4, "error"), ci=None, version=None, rebase=dict(state="unknown")),
        ]
        groups = [self.group("app", *rows)]
        plain = render(groups, width=80, now=0, color=False, links=False)
        header, _, *lines = plain.splitlines()
        for line, ci, rebase in zip(lines, ["✓ M✗", "?", "—", "?"], ["↑ Yes", "—", "—", "?"]):
            self.assertEqual(len(line), len(header))
            self.assertEqual(line[header.index("CI"):header.index("Rebase")].strip(), ci)
            self.assertEqual(line[header.index("Rebase"):header.index("Review")].strip(), rebase)
        self.assertNotIn(url, plain)
        rich = render(groups, width=120, now=0, color=True, links=True)
        self.assertEqual(labels(rich, url), ["✓", "?"])
        self.assertEqual(labels(rich, url + "/merge"), ["M✗"])

    def test_development_and_autofix_links_are_independent(self):
        chat_provider(self)
        chat = ChatRef("example", "development")
        fix = dict(idle(), state="running", chat_url="codex://threads/worker", since=10,
                   selected=True, enabled=True)
        row = dict(self.row(1, "complete"), chat=chat, autofix=fix)
        term = render([self.group("app", row)], width=110, now=190, color=True, links=True)
        self.assertEqual(labels(term, chat.url), [" ↗  "])
        self.assertEqual("".join(labels(term, fix["chat_url"])), "↻ Running 3m")

    def test_chat_cells_align_across_personal_stacks(self):
        chat_provider(self)
        chat = ChatRef("example", "development")
        parent = self.row(1, "pending")
        child = dict(self.row(2, "complete"), mine=True, parent=1, chat=chat)
        other = dict(self.row(301, "draft"), mine=True)
        groups = [self.group("app", parent, child, other)]
        plain = render(groups, width=80, now=0, color=False, links=False)
        header, _, first, second, third, _, _ = plain.splitlines()
        self.assertEqual(second.index("└─2"), third.index("301"))
        self.assertEqual(first.index("1"), header.index("MR"))
        start = header.index("Chat")
        for line, cell in [(first, " —  "), (second, " ↗  "), (third, " —  ")]:
            self.assertEqual(line[start:start + 4], cell)
            self.assertEqual(line.index("Draft:" if "Draft:" in line else "Change"),
                             header.index("Title"))
            self.assertEqual(len(line), len(header))
        self.assertNotIn("\033", plain)
        self.assertNotIn(chat.url, plain)
        rich = render(groups, width=80, now=0, color=True, links=True)
        self.assertEqual(labels(rich, "https://example.org/2"), ["2"])
        self.assertEqual(labels(rich, chat.url), [" ↗  "])
        self.assertIn("\033[36m", rich)
        self.assertEqual(rich.count("example://"), 1)
        mono = render(groups, width=80, now=0, color=False, links=True)
        self.assertEqual(labels(mono, chat.url), [" ↗  "])
        self.assertNotIn("\033[", mono)

    def test_deep_stack_with_pending_work_fits_a_narrow_terminal(self):
        rows = [self.row(1100 + i, "pending", since=1) for i in range(5)]
        for parent, child in zip(rows, rows[1:]):
            child["parent"] = parent["iid"]
        rows[0]["review"]["open"] = 2
        rows[0]["rebase"] = dict(state="direct")
        group = self.group("engine", *rows)
        plain = render([group], width=80, now=7201, color=False, links=False)
        header, _, *lines = plain.splitlines()
        self.assertIn("↑ Yes", lines[0])
        self.assertIn("◷ Pending 2h ● 2", lines[0])
        self.assertIn("└─1104", lines[4])
        self.assertLessEqual(len(header), 80)
        for line in lines[:5]:
            self.assertEqual(len(line), len(header))
            self.assertEqual(line.index("Change"), header.index("Title"))

    def test_waiting_stack_keeps_the_stage_and_open_count_in_redirected_output(self):
        rows = [self.row(1100 + i, "draft") for i in range(5)]
        for parent, child in zip(rows, rows[1:]):
            child["parent"] = parent["iid"]
        row = self.row(482, "waiting", since=1)
        row["review"].update(waiting_for="autofix", open=7)
        row["autofix"].update(state="running", since=2, chat_url="codex://threads/worker")
        groups = [self.group("ori-projects", *rows), self.group("scst", row)]
        plain = render(groups, width=110, now=901, color=False, links=False)
        self.assertIn("… Autofix 15m ● 7", plain)
        self.assertNotIn("Title / review", plain)
        self.assertLessEqual(max(map(len, plain.splitlines())), 110)

    def test_ci_follows_the_widest_visible_title_even_with_spare_room(self):
        long = dict(self.row(1, "complete"), title="界" * 20, rebase=dict(state="direct"))
        groups = [self.group("app", self.row(2, "draft")), self.group("engine", long)]
        for width in (160, 272):
            output = render(groups, width=width, now=0, color=False, links=False)
            header, _, short, _, wide, *_ = output.splitlines()
            self.assertEqual(header.index("CI") - header.index("Title"), 40 + 3)
            self.assertEqual(short.index("—", header.index("Title")), header.index("CI"))
            self.assertIn(long["title"] + "   —", wide)
            self.assertLess(len(header), width)

        narrow = render(groups, width=80, now=0, color=False, links=False)
        header, _, _, _, clipped, *_ = narrow.splitlines()
        self.assertIn("…", clipped)
        self.assertIn("↑ Yes", clipped)
        self.assertEqual(clipped.index("↑") + clipped.count("界"), header.index("Rebase"))
        self.assertLessEqual(len(header), 80)

    def test_review_fields_move_below_the_title_when_columns_would_disappear(self):
        row = dict(self.row(1, "pending"), rebase=dict(state="direct"), rounds=9)
        groups = [self.group("engine", row)]
        plain = render(groups, width=50, now=0, color=False, links=False)
        for value in ("Change 1", "CI", "Rebase ↑ Yes", "Review ◷ Pending", "Approval", "Autofix",
                      "Action —"):
            self.assertIn(value, plain)
        self.assertLessEqual(max(map(len, plain.splitlines())), 50)

    def test_only_wide_terminals_request_names_for_visible_ids(self):
        provider = chat_provider(self)
        ref = ChatRef("example", "topic")
        groups = [self.group("app", *(dict(self.row(i, "pending"), chat=ref) for i in (1, 2)))]

        def display(width=140, links=True):
            return render(groups, width=width, now=0, color=False, links=links)

        self.assertEqual(labels(display(119), ref.url), [" ↗  "] * 2)
        self.assertNotIn(ref.url, display(links=False))
        provider.names.assert_not_called()
        provider.names.return_value = {"topic": "First name"}
        self.assertEqual(display(120).count("↗ First name"), 2)
        provider.names.assert_called_once_with({"topic"})
        provider.names.return_value = {"topic": "New\nname\033"}
        self.assertEqual([s.rstrip() for s in labels(display(), ref.url)], ["↗ New name"] * 2)
        provider.names.return_value = {}
        self.assertEqual(labels(display(), ref.url), [" ↗  "] * 2)

    def test_wide_chat_cells_clip_names_and_keep_padding_inside_the_link(self):
        provider = chat_provider(self)
        first = ChatRef("example", "long")
        second = ChatRef("example", "short")
        groups = [self.group("app", dict(self.row(1, "pending"), chat=first),
                             dict(self.row(2, "complete"), chat=second), self.row(3, "draft"))]
        provider.names.return_value = {"long": "界" * 50, "short": "Dev"}
        for width in (120, 140, 170):
            rich = render(groups, width=width, now=0, color=True, links=True)
            short, = labels(rich, second.url)
            size = len(short)
            self.assertGreaterEqual(size, 12)
            self.assertLessEqual(size, 34)
            self.assertEqual(short, "↗ Dev".ljust(size))
            label, = labels(rich, first.url)
            self.assertTrue(label.rstrip().endswith("…"))
            self.assertEqual(len(label) + label.count("界"), size)
            self.assertEqual(rich.count("example://"), 2)

    def test_author_decisions_precede_waiting_and_drafts(self):
        rows = [dict(self.row(iid, "complete"), action=step)
                for iid, step in enumerate(mr_status.PRIORITY, 1)]
        self.assertEqual(sorted(reversed(rows), key=mr_status.request_order), rows)
        rows = [self.row(1, "pending", since=10), self.row(3, "pending", since=20),
                self.row(2, "pending", since=20), self.row(4, "pending")]
        self.assertEqual(sorted(reversed(rows), key=mr_status.request_order), rows)

    def test_ready_child_stays_below_parent(self):
        rows = [self.row(1, "pending"), self.row(2, "complete", target="1"),
                self.row(3, "complete", target="1", approved=True), self.row(4, "pending")]
        rows[2]["action"] = "merge"
        stacked = stacks.stack(sorted(rows, key=mr_status.request_order))
        self.assertEqual([(r["iid"], r["parent"]) for r in stacked],
                         [(4, None), (1, None), (3, 1), (2, 1)])

    def test_common_columns_numeric_links_and_one_empty_project_summary(self):
        first = self.group("app", self.row(1, "complete"), self.row(2, "draft"))
        last = self.group("long-name", dict(self.row(301, "pending"), reference="#301", mine=True))
        groups = [first, self.group("unused"), self.group("another"), last]
        plain = render(groups, width=80, now=0, color=False, links=False)
        header, gap, app, child, second_gap, other, _, total, empty = plain.splitlines()
        self.assertEqual(set(gap), {"─"})
        self.assertFalse(second_gap.strip())
        self.assertEqual(header.split(), ["Project", "MR", "Chat", "Title", "CI",
                                          "Rebase", "Review", "Approval", "Autofix", "Action"])
        self.assertTrue(app.startswith("app "))
        self.assertTrue(child.startswith(" "))
        self.assertTrue(other.startswith("long-name "))
        for line in (app, child, other):
            self.assertEqual(line.index("Draft:" if "Draft:" in line else "Change"),
                             header.index("Title"))
            self.assertEqual(len(line), len(header))
        self.assertNotIn("!1", plain)
        self.assertNotIn("#301", plain)
        self.assertEqual(total, "3 open · 1 draft · 1 clean · 0 with findings · 0 partial · "
                         "0 open findings")
        self.assertEqual(empty, "No open requests in unused, another")
        term = render(groups, width=80, now=0, color=False, links=True)
        self.assertEqual(labels(term, "https://example.org/301"), ["301"])
        self.assertNotIn("★ ", term)
        self.assertEqual(last["merge_requests"][0]["reference"], "#301")

    def test_no_header_for_empty_results_and_no_false_empty_on_failure(self):
        first, second = self.group("app"), self.group("driver")
        plain = render([first, second], width=80, now=0, color=False, links=False)
        self.assertEqual(plain.splitlines(), [
            "0 open · 0 drafts · 0 clean · 0 with findings · 0 partial · 0 open findings",
            "No open requests in app, driver",
        ])
        second["errors"].append("offline")
        text = render([first, second], width=80, now=0, color=False, links=False)
        self.assertIn("incomplete", text)
        self.assertIn("! driver  offline", text)
        self.assertIn("No open requests in app\n", text)
