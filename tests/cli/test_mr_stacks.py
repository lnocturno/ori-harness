"""Plan author work across registered projects without claiming a review."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ori.mr.state as mr_journal
from ori import cli as ori_cli
from ori.mr.inventory import fetch
from ori.mr.model import digest
from ori.mr.review.messages import signature
from ori.mr.review.session import Review
from ori.mr.snapshot import attach_ci
from ori.mr.threads import completion_marker
from ori.project import registry
from ori.project.registry import LocalProject
from tests.cli.test_mr_github import MESSAGES, VIEWER, Fixture
from tests.cli.test_mr_monitor import FakeGitLab, note, register_thread, version
from tests.fixture_projects import fixture


class StackTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home)))
        self.db = self.enterContext(mr_journal.writer("app"))
        self.lab = FakeGitLab()
        self.projects = {"app": self.lab}
        self.marked = {"app": set(), "driver": set()}
        self.errors = {}

    def record(self, api, iid, tid=None, root=None, *, project="app"):
        self.marked[project].add((api.scope, iid))
        db = self.enterContext(mr_journal.writer(project))
        review = Review(api, db, MESSAGES)
        if tid:
            register_thread(review, iid, tid, root)
        item = api.discussion_snapshot(iid)
        seen = review.observe(item)
        with db:
            review.state.save(item, "reviewed", passes=dict(required=[], results={}, paths=[]))
            db.execute("INSERT INTO followups VALUES (?, ?, ?, ?, ?)",
                            (api.scope, iid, digest(item["version"]), json.dumps(seen),
                             None if tid else 42))

    def add(self, iid, source, target="main", *, clean=False, base=None, **fields):
        v = version(iid, base=base or target, head=source, target=target)
        v["source_branch"] = source
        item = self.lab.add(iid, version=v, target_tip=target, author={"id": 1})
        item.update(fields)
        if clean:
            item["discussions"].append(dict(id="summary", status="comment",
                                            notes=[note(42, 1, body=completion_marker(v))]))
            self.record(self.lab, iid)
        else:
            item["discussions"].append(dict(id="one", status="open", notes=[note(1, 1)]))
            self.record(self.lab, iid, "one", 1)
        return item

    def discover(self, *args):
        def collect(entries, *, refresh, required):
            self.assertTrue(refresh)
            self.assertEqual(required, bool(args))
            for name in entries:
                api = self.projects[name]
                result = self.home, fixture(name), fetch(api, name, everyone=True)
                yield name, result, self.errors.get(name)

        entries = {name: LocalProject(self.home, autofix=True,
                                      autofix_requests=frozenset(self.marked[name]))
                   for name in self.projects}
        with (patch("ori.mr.inventory.registered", return_value=entries),
              patch("ori.mr.inventory.collect", collect)):
            return ori_cli.execute(ori_cli.parse_args(["mr", "fix", "stacks", "--json", *args]))

    def test_selection_is_local_scoped_and_persists_across_revisions_and_pauses(self):
        config = self.home / "ori-harness/config.toml"
        config.parent.mkdir()
        config.write_text(f'[projects.driver]\nrepository = "{self.home}"\nautofix = true\n'
                          f'[projects.app]\nrepository = "{self.home}"\nautofix = true\n')
        api = Fixture()
        self.enterContext(patch("ori.project.selection.checkout", return_value=self.home))
        self.enterContext(patch("ori.mr.forge.bind.open_forge",
                                return_value=(fixture("driver"), api)))

        def change(action):
            return ori_cli.execute(ori_cli.parse_args(["mr", "autofix", action, "1", "--json"]))

        self.assertFalse(registry.load().projects["driver"].selected(api.scope))
        fork = api.pr["head"]["repo"]
        api.pr["head"]["repo"] = api.target
        self.assertEqual(change("enable")["status"], "FAIL")  # Another author.
        api.pr["user"] = VIEWER
        api.pr["head"]["repo"] = fork
        self.assertEqual(change("enable")["status"], "FAIL")  # Fork.
        api.pr["head"]["repo"] = api.target
        api.pr["state"] = "closed"
        self.assertEqual(change("enable")["status"], "FAIL")
        self.assertFalse(registry.state_file().exists())
        api.pr["state"] = "open"
        for _ in range(2):
            self.assertTrue(change("enable")["enabled"])
        api.pr["head"]["sha"] = "next"
        projects = registry.load().projects
        self.assertEqual(projects["driver"].selected(api.scope), {1})
        self.assertFalse(projects["driver"].selected(api.scope + "-other"))
        self.assertFalse(projects["app"].selected(api.scope))
        registry.set_autofix("driver", api.scope, 2, True)
        config.write_text(config.read_text().replace("true", "false"))
        paused = registry.load().projects["driver"]
        self.assertFalse(paused.selected(api.scope))
        self.assertEqual(paused.autofix_requests, {(api.scope, 1), (api.scope, 2)})
        save = registry.set_autofix

        def disable(project, scope, iid, enabled):
            self.assertEqual((scope, iid, enabled), (api.scope, 1, False))
            with mr_journal.request_lock(scope, iid, skip_locked=True) as acquired:
                self.assertFalse(acquired)
            save(project, scope, iid, enabled)

        with (patch.object(api, "read", side_effect=AssertionError),
              patch.object(registry, "set_autofix", side_effect=disable)):
            for _ in range(2):
                self.assertFalse(change("disable")["enabled"])
                self.assertEqual(registry.load().projects["driver"].autofix_requests,
                                 {(api.scope, 2)})
        self.assertEqual(change("enable")["status"], "FAIL")
        self.assertEqual(registry.load().projects["driver"].autofix_requests, {(api.scope, 2)})
        self.assertFalse(api.writes)

    def test_manual_selection_stops_at_an_unmarked_child(self):
        self.add(1, "parent", clean=True, base="old")
        self.add(2, "middle", "parent", ci=dict(commit="middle", state="failed",
                                               current=True, url="ci"))
        leaf = self.add(3, "leaf", "middle", clean=True)
        self.marked["app"].clear()
        self.assertFalse(self.discover()["stacks"])
        self.marked["app"].update((self.lab.scope, iid) for iid in (1, 3))
        stack, = self.discover()["stacks"]
        parent, middle, child = stack["requests"]
        self.assertTrue(parent["actionable"])
        self.assertFalse(middle["actionable"])
        self.assertEqual((middle["threads"], middle["failed_ci"]), ([], {}))
        self.assertFalse(child["actionable"])
        leaf["version"]["base"] = "old-middle"
        stack, = self.discover()["stacks"]
        child = stack["requests"][-1]
        self.assertTrue(child["actionable"])
        self.assertEqual((child["parent"], child["target_tip"]), (2, "middle"))

    def test_one_executor_gets_the_whole_tree_in_dependency_order(self):
        self.add(3, "leaf", "child", clean=True)
        self.add(2, "child", "parent")
        self.add(4, "sibling", "parent")
        self.add(1, "parent", clean=True)
        self.add(5, "independent")
        self.add(6, "draft", "parent", draft=True)
        self.add(7, "colleague", "parent", author={"id": 2})
        self.add(8, "clean", clean=True)
        before = list(self.db.iterdump())
        result = self.discover("--project", "app")
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["dispatch"], dict(fork_turns="none", model="gpt-6.3-astra",
                                                  reasoning_effort="xhigh"))
        first, second = result["stacks"]
        self.assertEqual(first["repository"], str(self.home))
        self.assertEqual(first["account"], 1)
        self.assertEqual([(r["iid"], r["parent"], r["threads"]) for r in first["requests"]],
                         [(1, None, []), (2, 1, ["one"]), (3, 2, []), (4, 1, ["one"])])
        self.assertEqual([r["iid"] for r in second["requests"]], [5])
        self.assertEqual(list(self.db.iterdump()), before)

    def test_manual_stack_uses_the_autofix_profile(self):
        path = self.home / "ori-harness/execution.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text('[autofix]\nmodel = "editor"\neffort = "medium"\n')
        self.assertEqual(self.discover()["dispatch"],
                         dict(fork_turns="none", model="editor", reasoning_effort="medium"))

    def test_advancing_target_selects_a_reviewed_tree_without_findings(self):
        parent = self.add(1, "parent", clean=True)
        self.add(2, "child", "parent", clean=True)
        self.add(3, "leaf", "child", clean=True)
        self.add(4, "sibling", "parent", clean=True)
        self.add(5, "unrelated", "stable", clean=True)
        self.assertFalse(self.discover()["stacks"])

        parent["target_tip"] = "new-main"
        stack, = self.discover()["stacks"]
        self.assertEqual([(r["iid"], r["parent"], r["rebase"]["state"])
                          for r in stack["requests"]], [
            (1, None, "direct"), (2, 1, "inherited"), (3, 2, "inherited"), (4, 1, "inherited"),
        ])
        self.assertEqual(stack["requests"][0]["target_tip"], "new-main")
        self.assertFalse(any(r["threads"] for r in stack["requests"]))

    def test_rebase_scope_includes_descendants_but_excludes_parent_and_siblings(self):
        parent = self.add(1, "parent", clean=True)
        self.add(2, "child", "parent", clean=True, base="old-parent")
        self.add(3, "sibling", "parent", clean=True)
        self.add(4, "leaf", "child", clean=True)
        self.add(5, "next", "leaf", clean=True)
        stack, = self.discover()["stacks"]
        self.assertEqual([(r["iid"], r["actionable"]) for r in stack["requests"]],
                         [(1, False), (2, True), (4, True), (5, True), (3, False)])
        self.assertEqual([r["rebase"] for r in stack["requests"]], [
            dict(state="current"), dict(state="direct"), dict(state="inherited", ancestor=2),
            dict(state="inherited", ancestor=2), dict(state="current"),
        ])

        parent["target_tip"] = "new-main"
        stack, = self.discover()["stacks"]
        self.assertEqual({r["iid"]: r["rebase"].get("ancestor") for r in stack["requests"]},
                         {1: None, 2: None, 3: 1, 4: 2, 5: 2})

    def test_only_child_behind_keeps_its_parent_across_revisions(self):
        self.add(1, "parent", clean=True)
        child = self.add(2, "child", "parent", clean=True, base="old-parent")
        stack, = self.discover()["stacks"]
        self.assertEqual([(r["iid"], r["rebase"]["state"]) for r in stack["requests"]],
                         [(1, "current"), (2, "direct")])

        child["version"]["head"] = "new-child"
        stack, = self.discover()["stacks"]
        row = stack["requests"][1]
        self.assertEqual(row["reason"], "changed")
        self.assertEqual(row["rebase"]["state"], "direct")
        self.assertEqual(row["version"]["head"], "new-child")

    def test_failed_ci_alone_selects_the_whole_stack_on_every_pass(self):
        self.add(1, "parent", clean=True)
        child = self.add(2, "child", "parent", clean=True)
        self.add(3, "other", clean=True)
        child["ci"] = dict(commit="child", current=True, state="failed", url="pipeline",
                           evidence=["private job output"])
        before = list(self.db.iterdump())
        for _ in range(2):
            stack, = self.discover()["stacks"]
            self.assertEqual([(r["iid"], r["failed_ci"]) for r in stack["requests"]], [
                (1, {}), (2, {"head": {"commit": "child", "url": "pipeline"}}),
            ])
        self.assertEqual(list(self.db.iterdump()), before)

        for state in ("passed", "pending", "running", "skipped", "cancelled", "unknown"):
            with self.subTest(state=state):
                child["ci"]["state"] = state
                self.assertFalse(self.discover()["stacks"])

    def test_head_and_test_merge_failures_are_independent_and_revision_bound(self):
        item = self.add(1, "topic", clean=True)
        head = dict(commit="old", state="failed", url="head-checks")
        merge = dict(commit="merge", state="failed", url="merge-checks")
        parents = ["old-main", "topic"]

        def discover():
            attach_ci(item, head, "merge", lambda _: parents, lambda _: merge)
            return self.discover()["stacks"]

        self.assertFalse(discover())
        parents[0] = "main"
        stack, = discover()
        expected = {"merge": {"commit": "merge", "url": "merge-checks"}}
        self.assertEqual(stack["requests"][0]["failed_ci"], expected)
        head["commit"] = "topic"
        stack, = discover()
        expected["head"] = {"commit": "topic", "url": "head-checks"}
        self.assertEqual(stack["requests"][0]["failed_ci"], expected)

    def test_ci_failure_can_start_work_before_re_review(self):
        item = self.add(1, "topic", clean=True)
        item["version"]["head"] = "new"
        item["ci"] = dict(commit="new", current=True, state="failed", url=None)
        stack, = self.discover()["stacks"]
        row, = stack["requests"]
        self.assertEqual(row["failed_ci"]["head"]["commit"], "new")
        self.assertTrue(row["actionable"])

    def test_busy_child_does_not_hide_work_but_moved_target_still_blocks(self):
        self.add(1, "parent")
        child = self.add(2, "child", "parent")
        self.add(3, "other")
        plan = dict(worker="review", version=child["version"], action="full_review", started_at=1)
        with self.db:
            self.db.execute("INSERT INTO claims VALUES (?, 2, 'private', 9999999999, ?)",
                            (self.lab.scope, json.dumps(plan)))
        result = self.discover()
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["waiting"], [])
        stack, other = result["stacks"]
        self.assertEqual([r["review_active"] for r in stack["requests"]], [False, True])
        self.assertEqual(other["requests"][0]["iid"], 3)
        with self.db:
            self.db.execute("DELETE FROM claims")
        child["target_tip"] = "moved"
        self.assertEqual(self.discover()["waiting"][0]["pending"], {"2": "target_moved"})
        child["target_tip"] = "parent"
        child["version"]["head"] = "changed"
        row = self.discover()["stacks"][0]["requests"][1]
        self.assertEqual((row["reason"], row["threads"]), ("changed", ["one"]))

    def test_rebase_is_available_before_during_and_after_a_review(self):
        item = self.add(1, "topic", clean=True, base="old-main")
        with self.db:
            self.db.execute("DELETE FROM checkpoints")
            self.db.execute("DELETE FROM followups")
        stack, = self.discover()["stacks"]
        row, = stack["requests"]
        self.assertTrue(row["actionable"])
        self.assertEqual((row["review_active"], row["reason"]), (False, "new"))
        plan = dict(worker="review", version=item["version"], action="full_review", started_at=1)
        with self.db:
            self.db.execute("INSERT INTO claims VALUES (?, 1, 'private', 9999999999, ?)",
                            (self.lab.scope, json.dumps(plan)))
        for active, reason in ((True, "in_progress"), (False, "unfinished")):
            stack, = self.discover()["stacks"]
            row, = stack["requests"]
            self.assertTrue(row["actionable"])
            self.assertEqual((row["review_active"], row["reason"]), (active, reason))
            if active:
                Review(self.lab, self.db, MESSAGES).release(1, "private")

    def test_missing_registered_discussion_keeps_rebase_available(self):
        item = self.add(1, "topic", base="old-main")
        item["version"]["head"] = "new"
        item["discussions"].clear()
        result = self.discover()
        self.assertFalse(result["waiting"])
        row, = result["stacks"][0]["requests"]
        self.assertEqual(row["rebase"]["state"], "direct")
        self.assertEqual((row["reason"], row["threads"]), ("changed", []))

    def test_only_visible_findings_are_assigned_when_another_is_missing(self):
        item = self.add(1, "topic")
        register_thread(Review(self.lab, self.db, MESSAGES), 1, "gone", 2)
        stack, = self.discover()["stacks"]
        self.assertEqual(stack["requests"][0]["threads"], ["one"])
        item["discussions"].clear()
        self.assertFalse(self.discover()["stacks"])

    def test_mixed_and_unregistered_findings_cannot_trigger_work(self):
        item = self.add(1, "topic")
        item["discussions"][0]["notes"].append(note(2, 2))
        item["discussions"].append(dict(id="unsigned", status="open",
                                        notes=[note(3, 1, body=signature([]))]))
        self.assertFalse(self.discover()["stacks"])

    def test_unknown_topology_or_failed_refresh_keeps_other_forges_available(self):
        github = Fixture()
        github.pr["user"] = VIEWER
        github.pr["head"]["repo"] = github.target
        github.api(github.prefix + "/pulls/1/comments", payload=dict(commit_id="head", body="x"))
        self.record(github, 1, "t", 10, project="driver")
        self.projects["driver"] = github
        self.add(1, "a", "b")
        other = self.add(2, "b", "a")
        for reason in ("cyclic", "multiple", "offline", "unknown revision"):
            with self.subTest(reason=reason):
                if reason == "multiple":
                    other["version"]["source_branch"] = "a"
                if reason == "offline":
                    other["version"]["source_branch"] = "b"
                    other["version"]["target_branch"] = "main"
                    self.errors["app"] = "offline"
                if reason == "unknown revision":
                    self.errors.clear()
                    other["version"] = None
                result = self.discover()
                self.assertEqual(result["status"], "INCOMPLETE")
                self.assertIn(reason, result["errors"][0]["error"])
                stack, = result["stacks"]
                self.assertEqual(stack["project"], "driver")
                self.assertEqual(stack["requests"][0]["threads"], ["t"])
                self.assertEqual(stack["requests"][0]["rebase"]["state"], "direct")
