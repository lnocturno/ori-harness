"""Publish through the bound CLI using a bare repository and offline GitHub responses."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ori.mr.publish as publisher
from ori import cli as ori_cli
from ori.agents.chats import ChatRef
from ori.branch import operations as branches
from ori.common.git import git
from ori.journal import database
from ori.mr import chats, state
from tests.check.driver_reports import DriverReports
from tests.cli.test_mr_github import Fixture
from tests.fixture_projects import bind_fixture, fixture

UPSTREAM = "https://github.com/example/driver.git"
DRIVER = "https://github.com/example/sdk.git"
SOURCE = "fix/issue"
PASS = dict(status="PASS", report="verified")
FAIL = dict(status="FAIL", report="newer")


class PullRequests(Fixture):
    def __init__(self, repo, base, head):
        super().__init__(repo)
        self.target.update(id=1, fork=False)
        self.pr["head"]["repo"] = self.target
        self.pr["node_id"] = "node"
        self.pr["base"]["sha"] = self.base = base
        self.pr["head"].update(sha=head, ref=SOURCE)
        self.open = []
        self.delay = False

    def api(self, path, *, payload=None, paginate=False, method="POST"):
        if method == "PATCH":
            assert path == self.prefix + "/pulls/1"
            self.writes.append(payload)
            self.pr.update(payload)
            if self.lose_response:
                raise TimeoutError("lost response")
            return self.pr
        if path == "graphql":
            assert payload["variables"] == {"id": self.pr["node_id"]}
            self.tip_at_change = git(self.repo, "ls-remote", "origin", SOURCE).stdout.split()[0]
            draft = "convertPullRequestToDraft" in payload["query"]
            action = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
            assert action in payload["query"]
            self.pr["draft"] = draft
            self.writes.append(action)
            row = dict(id=self.pr["node_id"], isDraft=draft)
            return dict(data={action: dict(pullRequest=row)})
        if path.startswith(self.prefix + "/compare/"):
            return dict(merge_base_commit=dict(sha=self.base))
        owner = self.pr["head"]["repo"]["full_name"].split("/")[0]
        if path == self.prefix + f"/pulls?state=open&head={owner}%3Afix%2Fissue&per_page=100":
            assert paginate
            return [[], self.open]
        if path == self.prefix + "/pulls" and payload:
            self.writes.append(payload)
            if not self.delay:
                self.open.append(self.pr)
            if self.lose_response:
                raise TimeoutError("lost response")
            return self.pr
        return super().api(path, payload=payload, paginate=paginate, method=method)


class Publication(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1",
                                     XDG_STATE_HOME=str(self.home / "state"),
                                     GIT_ALLOW_PROTOCOL="file"))
        self.repo = self.home / "driver"
        self.path = self.home / "plan.json"
        self.body = self.home / "body"
        self.body.write_text("intent\n")
        self.upstream = self.home / "upstream.git"
        git(self.home, "init", "-q", "-b", "master", str(self.repo))
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.org")
        bind_fixture(self.repo, "driver")
        for marker in fixture("driver").required_files:
            path = self.repo / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.home, "clone", "--bare", "-q", str(self.repo), str(self.upstream))
        git(self.repo, "remote", "add", "origin", str(self.upstream))
        git(self.repo, "switch", "-c", SOURCE)
        (self.repo / "Makefile").write_text("feature\n")
        git(self.repo, "commit", "-qam", "feature")
        self.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.api = PullRequests(self.repo, self.base, self.head)
        self.enterContext(patch("ori.mr.forge.bind.GitHub", return_value=self.api))
        self.pushes = []

        def local(repo, *args, **kwargs):
            if args[0] == "push":
                self.pushes.append(args)
            return git(repo, *args, **kwargs)

        def urls(repo, *args):
            result = git(repo, *args)
            url = DRIVER if self.api.project == "example/sdk" else UPSTREAM
            result.stdout = result.stdout.replace(str(self.upstream), url)
            return result

        self.enterContext(patch("ori.mr.forge.origin.git", side_effect=urls))

        self.enterContext(patch.object(publisher, "git", side_effect=local))

    def cli(self, *args, status="PASS"):
        argv = ["mr", "publish", *map(str, args),
                "--repo", str(self.repo / "driver"), "--json"]
        with patch.object(sys, "stdout", io.StringIO()) as out:
            code = ori_cli.main(argv)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], status, result)
        self.assertEqual(code, {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[status])
        return result

    def prepare(self):
        plan = self.cli("prepare", "--head", self.head)
        self.path.write_text(json.dumps(plan))
        return plan

    def submit(self, *flags, report=None, status="PASS"):
        return self.cli("submit", "--plan", self.path, "--report-dir", report or self.home,
                        *flags, status=status)

    def create(self, *flags, **options):
        return self.submit("--title", "Fix", "--description-file", self.body, *flags, **options)

    def verify(self, status="PASS"):
        return self.cli("verify", "--plan", self.path, status=status)


class CheckedPublicationTest(Publication):
    def setUp(self):
        super().setUp()
        self.reports = DriverReports(self.repo, self.home / "reports")
        self.prepare()

    def verify_report(self, args):
        with patch.object(sys, "stdout", io.StringIO()) as out:
            code = ori_cli.main([*args, "--json"])
            self.assertEqual(code, 0, out.getvalue())
            return json.loads(out.getvalue())

    def test_default_and_explicit_check_verify_the_same_report(self):
        full = self.reports.save()
        args = ["report", "verify", str(full), "--repo", str(self.repo),
                "--base", self.base, "--ref", self.head]
        result = self.verify_report(args)
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual((result["scope"], result["report_scope"]), ("check", "check"))
        self.assertEqual(self.verify_report([*args, "--require", "check"]), result)
        self.assertEqual(self.verify_report([*args, "--host", "lab"]), result)
        with patch.object(sys, "stdout", io.StringIO()):
            self.assertEqual(ori_cli.main([*args, "--host", "other", "--json"]), 1)

    def test_collection_through_publication_and_readback(self):
        full = self.reports.save()
        result = self.create(report=full)
        self.assertEqual((result["status"], result["head"]), ("PASS", self.head))
        self.assertEqual(self.verify()["report"], str(full))
        self.assertEqual(git(self.upstream, "rev-parse", SOURCE).stdout.strip(), self.head)
        self.assertEqual((len(self.pushes), len(self.api.writes)), (1, 1))

    def prepare_rewrite(self):
        checked = self.head
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        self.head = git(self.repo, "commit-tree", tree, "-p", self.base,
                        "-m", "prepared series").stdout.strip()
        worktree = self.home / "series"
        git(self.repo, "worktree", "add", "--detach", str(worktree), self.head)
        branches.deliver_rewrite(self.repo, worktree, SOURCE, self.base, self.head, checked)
        self.api.pr["head"]["sha"] = self.head
        self.prepare()
        return checked

    def test_verified_delivery_preserves_report_but_publishes_final_sha(self):
        full = self.reports.save()
        checked = self.prepare_rewrite()
        args = ["report", "verify", str(full), "--repo", str(self.repo), "--branch", SOURCE,
                "--base", self.base, "--ref", self.head]
        result = self.verify_report(args)
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual((result["checked_head"], result["head"]), (checked, self.head))
        published = self.create(report=full)
        self.assertEqual(published["checked_head"], checked)
        self.assertEqual(self.verify()["checked_head"], checked)
        self.assertEqual(git(self.upstream, "rev-parse", SOURCE).stdout.strip(), self.head)

    def test_new_failure_on_final_sha_vetoes_original_report(self):
        full = self.reports.save()
        self.prepare_rewrite()
        self.reports.head = self.head
        self.reports.save(failed="kunit-run")
        result = self.create(report=full, status="FAIL")
        self.assertIn("required project checks failed", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_arbitrary_same_tree_commit_cannot_use_an_old_report(self):
        full = self.reports.save()
        git(self.repo, "commit", "--allow-empty", "-qm", "unrelated")
        self.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.prepare()
        result = self.create(report=full, status="FAIL")
        self.assertIn("no matching check report", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_new_guest_failure_during_gitlink_check_vetoes_a_pinned_report(self):
        full = self.reports.save()

        def finish_guest(*args):
            self.reports.save(failed="kunit-run")

        with patch.object(publisher, "verify_remote_gitlinks", side_effect=finish_guest):
            result = self.create(report=full, status="FAIL")
        self.assertIn("required project checks failed", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)
        self.assertFalse(self.path.with_suffix(".json.attempt").exists())

    def test_different_range_cannot_authorize_the_same_commit(self):
        from ori.check.common import dump, read_object

        folder = self.reports.save()
        manifest = folder / "input.json"
        dump(manifest, dict(read_object(manifest), base=self.head))
        result = self.create(report=folder, status="FAIL")
        self.assertIn("series base differs", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_damaged_evidence_cannot_reach_origin(self):
        full = self.reports.save()
        (full / "lint/0.log").write_text("{}")
        result = self.create(report=full, status="FAIL")
        self.assertIn("cannot verify validation report", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)
        self.assertFalse(self.path.with_suffix(".json.attempt").exists())


class GitHubPublicationTest(Publication):
    def setUp(self):
        super().setUp()
        self.check = self.enterContext(patch("ori.mr.publish.check_report", return_value=PASS))
        self.gitlinks = self.enterContext(patch.object(publisher, "verify_remote_gitlinks"))

    def existing(self):
        git(self.repo, "push", str(self.upstream), f"{self.base}:refs/heads/{SOURCE}")
        self.api.open.append(self.api.pr)

    def advance_target(self):
        target = git(self.repo, "commit-tree", f"{self.base}^{{tree}}", "-p", self.base,
                     "-m", "advance target").stdout.strip()
        git(self.repo, "push", str(self.upstream), f"{target}:refs/heads/master")
        return target

    def test_prepare_prints_a_readable_summary_by_default(self):
        with patch.object(sys, "stdout", io.StringIO()) as out:
            code = ori_cli.main(["mr", "publish", "prepare", "--repo", str(self.repo)])
        self.assertEqual(code, 0, out.getvalue())
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "PASS")
        self.assertIn(f"Source: {SOURCE}", lines)
        self.assertIn(f"Head: {self.head}", lines)
        self.assertIn("Target: master", lines)
        self.assertFalse(self.pushes or self.api.writes)

    def test_reject_failed_or_damaged_plans_before_push(self):
        plan = self.prepare()
        for contents in ("{", "{}", json.dumps(dict(plan, status="FAIL")),
                         json.dumps(dict(plan, required_check="osak"))):
            with self.subTest(contents=contents):
                self.path.write_text(contents)
                self.assertTrue(self.create(status="FAIL")["errors"])
                self.assertTrue(self.verify(status="FAIL")["errors"])
        self.assertFalse(self.pushes or self.api.writes)
        self.assertFalse(self.path.with_suffix(".json.attempt").exists())

    def test_forge_timeout_returns_a_blocked_diagnostic(self):
        timeout = subprocess.TimeoutExpired("gh", 120)
        with patch.object(self.api, "source_requests", side_effect=timeout):
            result = self.cli("prepare", status="BLOCKED")
        self.assertIn("timed out", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_sdk_uses_a_branch_on_github_with_project_checks(self):
        project = fixture("sdk")
        bind_fixture(self.repo, project.name)
        for marker in project.required_files:
            (self.repo / marker).touch()
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "driver")
        self.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.upstream, "branch", "main", self.base)
        self.api.project = project.github_repository
        self.api.prefix = f"repos/{self.api.project}"
        self.api.target.update(full_name=self.api.project)
        self.api.pr["head"].update(sha=self.head, repo=self.api.target)
        self.api.pr["base"]["ref"] = "main"
        plan = self.cli("prepare", "--head", self.head)
        self.path.write_text(json.dumps(plan))
        result = self.create()
        self.assertEqual(result["head"], self.head)
        self.assertEqual(self.api.writes[0]["head"], SOURCE)
        self.assertEqual(git(self.upstream, "rev-parse", SOURCE).stdout.strip(), self.head)
        self.check.assert_called()

    def test_repeat_after_push_stops_before_post_only_once(self):
        self.prepare()
        self.check.side_effect = [PASS, FAIL]
        self.create(status="FAIL")
        self.assertEqual(len(self.pushes), 1)
        self.assertFalse(self.path.with_suffix(".json.attempt").exists() or self.api.writes)
        self.check.side_effect = None
        self.create()
        self.assertEqual((len(self.api.writes), len(self.pushes)), (1, 1))

    def test_exact_push_and_readback_after_lost_response(self):
        self.api.lose_response = True
        plan = self.prepare()
        self.assertEqual((plan["base"], plan["head"]), (self.base, self.head))
        self.assertTrue(plan["guide"].endswith("/fixtures/driver/publish.md"))
        (self.repo / "Makefile").write_text("unrelated\n")
        result = self.create()
        self.assertEqual(result, dict(status="PASS", head=self.head, base=self.base,
                                      title_matches=True, description_matches=True,
                                      draft=False, url="pr", report="verified", action="recovered"))
        self.assertEqual(self.check.call_args.args,
                         (self.repo, self.home, self.head, SOURCE))
        self.assertEqual(self.check.call_args.kwargs, {"for_publication": True, "base": self.base})
        self.assertEqual((self.repo / "Makefile").read_text(), "unrelated\n")
        self.assertEqual(self.pushes, [("push", "--no-follow-tags", "--recurse-submodules=no",
                                        "origin", f"{self.head}:refs/heads/{SOURCE}")])
        self.assertEqual(self.api.writes, [dict(head=SOURCE, base="master", title="Fix",
                                                body="intent\n", draft=False)])
        self.assertEqual(git(self.upstream, "rev-parse", SOURCE).stdout.strip(), self.head)

    def test_publish_plan_pins_the_account_before_any_push_or_chat_write(self):
        plan = self.prepare()
        self.assertEqual((plan["local_project"], plan["scope"]), ("driver", self.api.scope))
        self.api.scope += "-different"
        self.assertIn("account changed", self.create(status="FAIL")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)
        self.assertFalse(database.path("driver").exists())

    def test_manual_submission_and_recovery_pin_the_local_project(self):
        plan = self.prepare()
        other = SimpleNamespace(name="other", required_check=plan["required_check"])
        with patch.object(publisher, "open_forge", return_value=(other, self.api)):
            self.assertIn("project or account changed", self.create(status="FAIL")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)
        self.api.delay = self.api.lose_response = True
        chat = ChatRef("editor", "publishing-chat")
        with patch("ori.agents.chats.current", return_value=chat):
            self.create(status="BLOCKED")
        self.api.open.append(self.api.pr)
        with patch.object(publisher, "open_forge", return_value=(other, self.api)):
            self.assertIn("project or account changed", self.verify(status="FAIL")["errors"][0])
        self.assertEqual((len(self.api.writes), len(self.pushes)), (1, 1))
        for project in ("driver", "other"):
            self.assertFalse(database.path(project).exists())
        self.verify()
        with state.reader("driver") as db:
            self.assertEqual(chats.links(db, self.api.scope), {1: chat})

    def test_inconclusive_post_allows_only_readback_of_recorded_request(self):
        self.prepare()
        self.api.delay = self.api.lose_response = True
        original = ChatRef("editor", "submitting-chat")
        with patch("ori.agents.chats.current", return_value=original):
            result = self.create("--draft", status="BLOCKED")
        self.assertIn("creation unconfirmed", result["errors"][0])
        self.assertIn("already attempted", self.create(status="BLOCKED")["errors"][0])
        self.assertIn("cannot confirm", self.verify(status="FAIL")["errors"][0])
        self.api.open.append(self.api.pr)
        self.assertIn("draft", self.verify(status="FAIL")["errors"][0])
        self.api.pr.update(draft=True, body="different")
        self.body.write_text("different")
        self.assertIn("description", self.verify(status="FAIL")["errors"][0])
        self.assertFalse(database.path("driver").exists())
        self.api.pr["body"] = "intent"
        with patch("ori.agents.chats.current", return_value=ChatRef("other", "recovery")):
            self.assertTrue(self.verify()["draft"])
        with state.reader("driver") as db:
            self.assertEqual(chats.links(db, self.api.scope), {1: original})
        self.assertNotIn(original.thread_id, json.dumps(self.api.writes))
        self.assertEqual((len(self.api.writes), len(self.pushes)), (1, 1))
        self.gitlinks.assert_called_once()

    def test_creation_requires_both_text_arguments_before_push(self):
        self.prepare()
        for flags in ((), ("--title", "Fix"), ("--description-file", self.body),
                      ("--title", "  ", "--description-file", self.body)):
            with self.subTest(flags=flags):
                result = self.submit(*flags, status="FAIL")
                self.assertIn("--title and --description-file", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)
        self.assertFalse(self.path.with_suffix(".json.attempt").exists())

    def test_incomplete_text_update_stops_before_reading_a_file_or_marking_draft(self):
        self.existing()
        self.prepare()
        missing = self.home / "missing"
        for flags in (("--title", "Fix"), ("--description-file", missing),
                      ("--title", "  ", "--description-file", missing)):
            with self.subTest(flags=flags):
                result = self.submit("--draft", *flags, status="FAIL")
                self.assertIn("--title and --description-file", result["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)
        self.assertFalse(self.path.with_suffix(".json.attempt").exists())

    def test_existing_pr_keeps_its_text_and_ready_state(self):
        self.existing()
        self.api.pr.update(title="old", body="edited")
        self.assertEqual(self.prepare()["existing"], 1)
        self.body.unlink()
        result = self.submit()
        self.assertEqual(result["action"], "reused")
        self.assertFalse(result["draft"])
        attempt = json.loads(self.path.with_suffix(".json.attempt").read_text())
        self.assertNotIn("title", attempt["request"])
        self.assertNotIn("description", attempt["request"])
        self.api.pr.update(title="new title", body="edited after push")
        self.assertEqual(self.verify(), result)
        self.assertNotIn("title_matches", result)
        self.assertNotIn("description_matches", result)
        self.assertFalse(self.api.writes)
        self.assertEqual(git(self.upstream, "rev-parse", SOURCE).stdout.strip(), self.head)

    def test_update_writes_and_verifies_the_requested_text(self):
        self.existing()
        self.prepare()
        self.body.write_text("New scope\n")
        result = self.submit("--title", "New title", "--description-file", self.body)
        self.assertEqual(result["action"], "reused")
        self.assertTrue(result["title_matches"] and result["description_matches"])
        self.assertEqual(self.api.writes, [dict(title="New title", body="New scope\n")])
        self.assertEqual(git(self.upstream, "rev-parse", SOURCE).stdout.strip(), self.head)

    def test_lost_update_response_allows_only_verification_of_the_saved_pair(self):
        self.existing()
        self.prepare()
        self.api.lose_response = True
        self.body.write_text("Revised\n")
        args = ("--title", self.api.pr["title"], "--description-file", self.body)
        self.assertIn("lost response", self.submit(*args, status="BLOCKED")["errors"][0])
        self.assertIn("already attempted", self.submit(*args, status="BLOCKED")["errors"][0])
        self.body.unlink()
        self.assertTrue(self.verify()["description_matches"])
        self.api.pr["title"] = "Edited later"
        self.assertIn("title", self.verify(status="FAIL")["errors"][0])
        self.assertEqual(self.api.writes, [dict(body="Revised\n")])
        self.assertEqual(len(self.pushes), 1)

    def test_matching_text_needs_no_write(self):
        self.existing()
        self.prepare()
        result = self.submit("--title", "Fix", "--description-file", self.body)
        self.assertTrue(result["title_matches"] and result["description_matches"])
        self.assertFalse(self.api.writes)

    def test_unconfirmed_text_keeps_the_pr_in_draft(self):
        self.existing()
        self.api.pr.update(draft=True)
        self.prepare()
        with patch.object(self.api, "update_text") as update:
            result = self.submit("--ready", "--title", "New", "--description-file", self.body,
                                 status="FAIL")
        update.assert_called_once()
        self.assertIn("title", result["errors"][0])
        self.assertFalse(self.api.writes)

    def test_existing_pr_base_can_lag_the_pinned_target(self):
        self.existing()
        target = self.advance_target()
        plan = self.prepare()
        self.assertEqual((plan["base"], plan["target_tip"]), (self.base, target))
        with patch.object(self.api, "api", wraps=self.api.api) as calls:
            self.assertEqual(self.submit()["action"], "reused")
            calls.assert_any_call(f"{self.api.prefix}/compare/{target}...{self.head}?per_page=1")
        self.assertEqual(self.verify()["status"], "PASS")
        self.assertFalse(self.api.writes)

    def test_verify_rejects_target_movement_even_when_pr_and_merge_base_are_unchanged(self):
        self.prepare()
        self.create()
        self.advance_target()
        self.assertIn("remote target moved", self.verify(status="BLOCKED")["errors"][0])

    def test_target_movement_during_readback_keeps_the_pr_in_draft(self):
        self.existing()
        self.api.pr.update(draft=True)
        self.prepare()
        read = self.api.read

        def move_target(iid):
            self.api.pr["base"]["sha"] = self.advance_target()
            return read(iid)

        with patch.object(self.api, "read", side_effect=move_target):
            result = self.submit("--ready", status="BLOCKED")
        self.assertIn("remote target moved", result["errors"][0])
        self.assertFalse(self.api.writes)

    def test_existing_draft_requires_explicit_ready_after_push(self):
        self.existing()
        self.api.pr.update(draft=True)
        self.prepare()
        self.assertTrue(self.submit()["draft"])
        self.assertFalse(self.api.writes)
        self.path = self.home / "ready.json"
        self.prepare()
        self.assertFalse(self.submit("--ready")["draft"])
        self.assertEqual(self.api.writes, ["markPullRequestReadyForReview"])

    def test_mark_existing_pr_draft_before_pushing_the_new_commit(self):
        self.existing()
        self.prepare()
        self.assertTrue(self.submit("--draft")["draft"])
        self.assertEqual(self.api.writes, ["convertPullRequestToDraft"])
        self.assertEqual(self.api.tip_at_change, self.base)

    def test_full_pass_is_mandatory_and_rechecked_before_creation(self):
        self.prepare()
        self.create("--require", "tests", status="FAIL")
        self.cli("submit", "--plan", self.path, "--title", "Fix",
                 "--description-file", self.body, status="FAIL")
        self.check.side_effect = [FAIL]
        self.assertIn("newer", self.create(status="FAIL")["errors"][0])
        self.gitlinks.assert_called_once()
        self.assertFalse(self.pushes or self.api.writes)

    def test_retarget_during_gitlink_check_stops_before_push(self):
        self.existing()
        self.prepare()
        self.gitlinks.side_effect = lambda *_: self.api.pr["base"].update(ref="release")
        self.assertIn("another target", self.submit(status="FAIL")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_closed_pr_is_never_replaced(self):
        self.existing()
        self.prepare()
        self.api.open.clear()
        self.assertIn("changed since preparation", self.submit(status="FAIL")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_reject_wrong_repository_and_ambiguous_push_destinations(self):
        self.prepare()
        git(self.repo, "remote", "set-url", "--push", "origin", DRIVER)
        self.assertIn("push URL", self.create(status="FAIL")["errors"][0])
        git(self.repo, "remote", "set-url", "--add", "--push", "origin", UPSTREAM)
        self.assertIn("single origin", self.create(status="FAIL")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_reject_stale_base_and_same_tree_rewrite(self):
        self.prepare()
        plan = json.loads(self.path.read_text())
        self.path.write_text(json.dumps(dict(plan, base=self.head)))
        self.assertIn("merge base changed", self.create(status="FAIL")["errors"][0])
        self.path.write_text(json.dumps(plan))
        git(self.repo, "commit", "--allow-empty", "-qm", "new tip")
        self.assertIn("source branch moved", self.create(status="FAIL")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_remote_source_race_before_push(self):
        self.prepare()
        self.gitlinks.side_effect = lambda *_: git(
            self.repo, "push", str(self.upstream), f"{self.base}:refs/heads/{SOURCE}"
        )
        self.assertIn("remote source branch moved", self.create(status="BLOCKED")["errors"][0])
        self.assertFalse(self.pushes or self.api.writes)

    def test_target_movement_while_reading_post_push_report_stops_creation(self):
        self.prepare()

        def move_target(*args, **kwargs):
            if self.pushes:
                git(self.repo, "push", str(self.upstream), f"{self.head}:refs/heads/master")
            return PASS

        self.check.side_effect = move_target
        self.assertIn("remote target moved", self.create(status="BLOCKED")["errors"][0])
        self.assertEqual(len(self.pushes), 1)
        self.assertFalse(self.api.writes)

    def test_final_readback_rejects_an_unexpected_github_merge_base(self):
        self.prepare()
        self.api.base = self.head
        self.assertIn("pr: expected", self.create(status="FAIL")["errors"][0])
        self.api.base = self.base
        self.api.merge_bases.clear()
        self.assertEqual(self.verify()["status"], "PASS")
        self.assertEqual(len(self.api.writes), 1)
