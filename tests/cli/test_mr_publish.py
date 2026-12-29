"""Exercise publication with real local Git refs and an in-memory GitLab project."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ori.mr.state as mr_journal
from ori import cli as ori_cli
from ori.agents.chats import ChatRef
from ori.common.git import CheckBlocked, CheckError, git
from ori.journal import database
from ori.journal import store as journal
from ori.mr import chats, fix
from ori.mr.dispatcher import author, plan, queue, store
from ori.mr.fix import Author
from ori.mr.forge.gitlab import GitLab
from ori.mr.publish import prepare, publish, verify, verify_commit_gitlinks
from ori.project import registry
from tests.fixture_projects import bind_fixture


class Project(GitLab):
    host = "gitlab.test"
    scope = "gitlab/gitlab.test/7/1"
    project = "team/app"
    project_id = 7
    squash_option = "default_on"
    mrs = "/projects/7/merge_requests"

    def __init__(self, repo):
        self.repo = repo
        self.url = str(repo.parent / "remote.git")
        self.rows = []
        self.lose_response = False

    def matches_origin(self, url):
        return url == self.url or super().matches_origin(url)

    def get(self, path, **params):
        if path == self.mrs:
            return self.rows.copy()
        return next(r.copy() for r in self.rows if path == f"{self.mrs}/{r['iid']}")

    def post(self, path, data, method="POST"):
        if method == "PUT":
            row, = self.rows
            assert path == f"{self.mrs}/{row['iid']}"
            if "squash" in data:
                row["squash_on_merge"] = data["squash"]
            else:
                row.update(data)
                if "title" in data:
                    row["draft"] = row["title"].startswith("Draft: ")
            return row.copy()
        head = git(self.repo, "rev-parse", "origin/" + data["source_branch"]).stdout.strip()
        base = git(self.repo, "rev-parse", "origin/" + data["target_branch"]).stdout.strip()
        row = dict(iid=len(self.rows) + 1, web_url="https://gitlab.test/mr/1",
                   sha=head, diff_refs=dict(head_sha=head, base_sha=base), state="opened",
                   source_project_id=7, target_project_id=7, squash_on_merge=data["squash"],
                   draft=data["title"].startswith("Draft: "), **data)
        self.rows.append(row)
        if self.lose_response:
            raise subprocess.TimeoutExpired("glab api", 30)
        return row.copy()


class PublicationFixture(unittest.TestCase):
    with_gitlink = False

    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(tmp / "state")))
        self.report = self.enterContext(patch("ori.mr.publish.check_report",
                                             return_value=dict(status="PASS", report="ok")))
        self.repo = tmp / "app"
        self.origin = tmp / "remote.git"
        git(tmp, "init", "-q", "--bare", str(self.origin))
        git(tmp, "init", "-q", "-b", "develop", str(self.repo))
        git(self.repo, "config", "user.name", "Author")
        git(self.repo, "config", "user.email", "author@example.org")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        self.commit("base")
        if self.with_gitlink:
            bind_fixture(self.repo, "app")
            (self.repo / "app").mkdir()
            (self.repo / "app/Makefile").touch()
            git(self.repo, "add", "app/Makefile")
            self.lib = git(self.repo, "rev-parse", "HEAD").stdout.strip()
            git(self.repo, "update-index", "--add", "--cacheinfo", "160000",
                self.lib, "app/lib")
            self.commit("pin Library")
        git(self.repo, "push", "origin", "develop")
        git(self.repo, "switch", "-c", "topic")
        self.commit("feature")
        self.api = Project(self.repo)
        self.plan = prepare(self.api, "app", None, "develop")

    def publish(self, plan, title=None, description=None, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            body = None
            if description is not None:
                body = Path(tmp) / "body"
                body.write_text(description)
            return publish(self.api, plan, title=title, description_file=body, folder=Path(tmp),
                           attempt=Path(tmp) / "attempt", **kwargs)

    def commit(self, msg):
        (self.repo / "file").write_text(msg)
        git(self.repo, "add", "file")
        git(self.repo, "-c", "commit.gpgsign=false", "commit", "-qm", msg)


class FixPublicationTest(PublicationFixture):
    def setUp(self):
        super().setUp()
        self.entry = registry.LocalProject(self.repo, autofix=True,
                                           autofix_requests=frozenset({(self.api.scope, 1)}))
        self.enterContext(patch.object(registry, "load",
                                       side_effect=lambda: registry.Registry({"app": self.entry})))
        self.api.user_id = 1
        self.publish(self.plan, "Feature", "body")
        git(self.repo, "switch", "-c", "candidate")
        self.row, = self.api.rows
        self.row["author"] = dict(id=1)
        self.old = self.plan["head"]
        self.db = self.enterContext(mr_journal.writer("app"))
        self.author = Author(self.api, self.db)
        self.enterContext(patch.object(self.api, "discussions", return_value=[]))
        self.enterContext(patch.object(self.api, "branch_tip", return_value=self.plan["base"]))
        refs = dict(id=1, head=self.old, base=self.plan["base"], start=self.plan["base"])
        self.enterContext(patch.object(self.api, "diff_refs", return_value=(refs, 1)))

    def candidate(self):
        return prepare(self.api, "app", "topic", "develop", topic="candidate")

    def prepare_fix(self):
        self.notes = [dict(id=11, author=dict(id=1), body="Missing check")]
        self.thread = dict(id="one", status="open", notes=self.notes)
        with self.db:
            self.db.execute("INSERT INTO agent_threads VALUES (?, 1, 'one', 11)",
                            (self.api.scope,))
        self.api.discussions.return_value = [self.thread]
        self.pin = self.author.inspect(1)["fix_snapshot"]
        self.commit("repair")
        self.plan = self.candidate()

    def submit(self, **kwargs):
        return self.publish(self.plan, fix_snapshot=self.pin, **kwargs)

    def start_review(self):
        with self.db:
            plan = dict(worker="review", action="full_review", started_at=1,
                        version=self.author.inspect(1)["version"])
            self.db.execute("INSERT INTO claims VALUES (?, 1, 'busy', 9999999999, ?)",
                            (self.api.scope, json.dumps(plan)))

    def test_discussion_read_allows_a_concurrent_review_commit(self):
        def discussions(iid):
            self.api.discussions.side_effect = None
            self.start_review()
            return []

        self.db.execute("PRAGMA busy_timeout=0")
        self.api.discussions.side_effect = discussions
        project = SimpleNamespace(name="app", review_language="en")
        with (patch("ori.mr.fix.selection.checkout", return_value=self.repo),
              patch("ori.mr.fix.mr_forge.open_forge", return_value=(project, self.api))):
            result = fix.run(SimpleNamespace(iid=1, command="threads", autofix=False))
        self.assertTrue(result["review_active"])

    def scheduled(self, *, prepared=False):
        self.prepare_fix()
        thread = "00000000-0000-0000-0000-000000000003"
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=thread))
        self.enterContext(patch("ori.mr.forge.bind.open_forge",
                                return_value=(SimpleNamespace(name="app"), self.api)))
        db = self.enterContext(store.ledger())
        snapshot = self.author.inspect(1)
        if prepared:
            git(self.repo, "update-ref", snapshot["prepared_ref"], self.plan["head"], "")
        member = dict(iid=1, actionable=True, parent=None, version=snapshot["version"],
                      target_tip=snapshot["target_tip"], failed_ci={},
                      rebase=dict(state="direct"))
        job = plan.Task("autofix", "app", self.api.scope, 1, (1,), member["version"]["id"],
                        "assigned", "AUTOFIX app !1", "", self.old, before_review=True)
        with db:
            queue.reserve(db, queue.observe(db, job, 1), 1)
            db.execute("UPDATE attempts SET thread=?, started=unixepoch()", (thread,))
        author.pin_stack(self.author, [member], {1: self.api.discussion_snapshot(1)})
        author.capture(db, 1, [member])
        return db, member

    def test_revocation_blocks_a_scheduled_push_even_without_an_explicit_snapshot(self):
        db, _ = self.scheduled()
        self.entry = registry.LocalProject(self.repo, autofix=True)
        with self.assertRaisesRegex(CheckError, "autofix disabled"):
            self.publish(self.plan)
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)
        self.assertEqual(git(self.repo, "rev-parse", "candidate").stdout.strip(), self.plan["head"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)
        self.assertIsNone(author.outcomes(db, 1)[0]["result"])

    def record_deferral(self, *flags, thread="one", head=None):
        self.entry = replace(self.entry, ref="develop")
        self.row["web_url"] = "https://gitlab.test/team/app/-/merge_requests/1"
        args = ori_cli.parse_args([
            "journal", "add", "file", "--project", "app", "--title", "Lost update",
            "--mr", self.row["web_url"], "--thread", thread, "--head", head or self.old,
            "--base", self.plan["base"], "--reason", "Present on develop", "--json", *flags,
        ])
        with patch("sys.stdin", io.StringIO("Reproduces at entry.")):
            return ori_cli.execute(args)

    def test_scheduled_journal_entry_requires_selection_even_without_the_flag(self):
        self.scheduled()
        enabled = self.entry
        self.entry = replace(enabled, autofix_requests=frozenset())
        self.assertIn("autofix disabled", self.record_deferral()["errors"][0])
        self.entry = enabled
        self.notes.append(dict(id=12, author=dict(id=1), body="More evidence"))
        self.assertIn("discussions changed", self.record_deferral()["errors"][0])
        self.notes.pop()
        self.start_review()
        self.assertIn("reviewer is active", self.record_deferral()["errors"][0])
        self.assertFalse(self.db.execute("SELECT 1 FROM observations").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM discussions").fetchone())

    def test_manual_autofix_holds_the_request_lock_through_journal_commit(self):
        self.prepare_fix()
        enabled = self.entry
        add = journal.add

        def locked_add(*args, **kwargs):
            with mr_journal.request_lock(self.api.scope, 1, skip_locked=True) as acquired:
                self.assertFalse(acquired)
                return add(*args, **kwargs)

        with (patch("ori.mr.forge.bind.open_forge",
                    return_value=(SimpleNamespace(name="app"), self.api)),
              patch.object(journal, "add", side_effect=locked_add) as write):
            self.entry = replace(enabled, autofix=False)
            self.assertIn("autofix disabled", self.record_deferral("--autofix")["errors"][0])
            self.entry = enabled
            self.assertEqual(self.record_deferral("--autofix", thread="other")["status"], "FAIL")
            stale = self.record_deferral("--autofix", head=self.plan["head"])
            self.assertIn("expected the reviewed head", stale["errors"][0])
            write.assert_not_called()
            self.assertTrue(self.record_deferral("--autofix")["created"])
            write.assert_called_once()
        self.assertEqual(self.db.execute("SELECT thread FROM discussions").fetchall(), [("one",)])

    def test_revoked_author_can_only_record_interruption(self):
        db, member = self.scheduled()
        self.entry = registry.LocalProject(self.repo, autofix=True)
        args = SimpleNamespace(iid=1, repo=self.repo, project=None, reason="revoked")
        for result, head in (("prepared", self.plan["head"]), ("no_changes", None)):
            args.result, args.head = result, head
            with self.assertRaisesRegex(CheckError, "autofix disabled"):
                author.result(db, args)
            self.assertEqual(git(self.repo, "rev-parse", "--verify", "--quiet",
                                 member["prepared_ref"], check=False).returncode, 1)
            self.assertIsNone(author.outcomes(db, 1)[0]["result"])
        args.result = "interrupted"
        author.result(db, args)
        self.assertEqual(author.outcomes(db, 1)[0]["result"], "interrupted")

    def test_project_pause_blocks_a_manual_stack_snapshot(self):
        self.prepare_fix()
        self.entry = registry.LocalProject(self.repo, autofix_requests=self.entry.autofix_requests)
        with self.assertRaisesRegex(CheckError, "autofix disabled"):
            self.submit()
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def locked_git(self, repo, *args, **kwargs):
        if args[0] in ("update-ref", "push"):
            with mr_journal.request_lock(self.api.scope, 1, skip_locked=True) as acquired:
                self.assertFalse(acquired)
        return git(repo, *args, **kwargs)

    def test_autofix_never_creates_a_missing_local_source(self):
        git(self.repo, "branch", "-D", "topic")
        self.prepare_fix()
        self.assertEqual(self.plan["local_tip"], "")
        with self.assertRaisesRegex(CheckError, "guarded submission"):
            self.publish(self.plan)
        enabled = self.entry
        self.entry = registry.LocalProject(self.repo, autofix=True)
        with self.assertRaisesRegex(CheckError, "autofix disabled"):
            self.submit()
        self.assertFalse(git(self.repo, "branch", "--list", "topic").stdout)
        self.entry = enabled
        with patch("ori.mr.publish.git", side_effect=self.locked_git):
            result = self.publish_update()
        self.assertIn("topic", result["source_warning"])
        self.assertFalse(git(self.repo, "branch", "--list", "topic").stdout)
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])
        self.assertEqual(self.report.call_args.args[3], "candidate")

    def test_autofix_preserves_a_checked_out_or_concurrently_changed_source(self):
        self.prepare_fix()
        git(self.repo, "switch", "topic")
        with self.assertRaisesRegex(CheckError, "checked out"):
            self.submit()
        git(self.repo, "switch", "candidate")

        def race(repo, *args, **kwargs):
            if args[0] == "update-ref":
                git(repo, "update-ref", "refs/heads/topic", self.plan["base"], self.old)
            return self.locked_git(repo, *args, **kwargs)

        with patch("ori.mr.publish.git", side_effect=race), self.assertRaises(CheckBlocked):
            self.submit()
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.plan["base"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_autofix_rejects_tracking_updates_to_a_local_branch(self):
        git(self.repo, "switch", "topic")
        self.commit("local only")
        git(self.repo, "switch", "candidate")
        self.prepare_fix()

        def change_tracking(repo, *args, **kwargs):
            if args[0] == "update-ref":
                git(repo, "config", "remote.origin.fetch", "+refs/heads/topic:refs/heads/topic")
            return self.locked_git(repo, *args, **kwargs)

        with (patch("ori.mr.publish.git", side_effect=change_tracking),
              self.assertRaisesRegex(CheckError, "remote.origin.fetch")):
            self.submit()
        with self.assertRaisesRegex(CheckError, "remote.origin.fetch"):
            self.candidate()
        local = git(self.repo, "rev-parse", "topic").stdout.strip()
        self.assertEqual(local, self.plan["local_tip"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_rejected_push_leaves_the_source_ready_for_a_new_autofix_pass(self):
        self.prepare_fix()
        hook = self.origin / "hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        git(self.origin, "config", "core.hooksPath", str(hook.parent))
        hook.write_text("#!/bin/sh\necho 'reject first push' >&2\nexit 1\n")
        hook.chmod(0o755)
        attempt = self.repo.parent / "plan.attempt"
        with self.assertRaisesRegex(CheckBlocked, "reject first push"):
            publish(self.api, self.plan, folder=self.repo, attempt=attempt, fix_snapshot=self.pin)
        with self.assertRaisesRegex(CheckBlocked, "remote source"):
            verify(self.api, self.plan, attempt)
        for repo in (self.repo, self.origin):
            self.assertEqual(git(repo, "rev-parse", "topic").stdout.strip(), self.old)
        head = self.plan["head"]
        hook.unlink()
        self.plan = self.candidate()
        self.assertEqual(self.plan["head"], head)
        self.publish_update()
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), head)

    def test_local_edit_during_push_survives_confirmed_autofix(self):
        self.prepare_fix()

        def race(repo, *args, **kwargs):
            if args[0] == "push":
                git(repo, "update-ref", "refs/heads/topic", self.plan["base"], self.old)
            return self.locked_git(repo, *args, **kwargs)

        with patch("ori.mr.publish.git", side_effect=race):
            result = self.publish_update()
        self.assertIn("topic", result["source_warning"])
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.plan["base"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])

    def checkout_race(self, command):
        self.prepare_fix()
        other = self.repo.parent / "other"
        git(self.repo, "worktree", "add", "--detach", str(other), self.old)

        def race(repo, *args, **kwargs):
            if args[0] == command:
                git(other, "switch", "topic")
            return self.locked_git(repo, *args, **kwargs)

        with patch("ori.mr.publish.git", side_effect=race):
            result = self.publish_update()
        self.assertIn("topic", result["source_warning"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])
        self.assertEqual(git(other, "symbolic-ref", "HEAD").stdout.strip(), "refs/heads/topic")
        self.assertEqual(git(other, "rev-parse", "HEAD").stdout.strip(), self.old)
        self.assertFalse(git(other, "status", "--porcelain").stdout)

    def test_checkout_after_the_last_worktree_scan_keeps_a_consistent_index(self):
        self.checkout_race("update-ref")

    def test_checkout_during_push_keeps_the_original_head(self):
        self.checkout_race("push")

    def test_pause_during_final_remote_check_blocks_the_push(self):
        self.prepare_fix()

        def pause(repo, *args, **kwargs):
            if args[0] == "ls-remote":
                with mr_journal.request_lock(self.api.scope, 1, skip_locked=True) as acquired:
                    if not acquired:
                        self.entry = registry.LocalProject(
                            self.repo, autofix_requests=self.entry.autofix_requests)
            self.assertNotEqual(args[0], "push")
            return git(repo, *args, **kwargs)

        with (patch("ori.mr.publish.git", side_effect=pause),
              self.assertRaisesRegex(CheckError, "autofix disabled")):
            self.submit()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_pause_during_push_keeps_the_receipt_and_local_source(self):
        db, _ = self.scheduled()

        def pause(repo, *args, **kwargs):
            if args[0] == "push":
                self.entry = registry.LocalProject(
                    self.repo, autofix_requests=self.entry.autofix_requests)
            return self.locked_git(repo, *args, **kwargs)

        with patch("ori.mr.publish.git", side_effect=pause):
            result = self.publish_update()
        self.assertIn("topic", result["source_warning"])
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)
        saved, = author.outcomes(db, 1)
        self.assertEqual((saved["result"], saved["sha"]), ("published", self.plan["head"]))

    def test_lost_push_response_allows_readback_and_a_fresh_repair(self):
        self.prepare_fix()
        attempt = self.repo.parent / "plan.attempt"
        options = dict(folder=self.repo, attempt=attempt, fix_snapshot=self.pin)

        def lose_response(repo, *args, **kwargs):
            if args[0] == "push":
                self.assertTrue(attempt.exists())
                self.locked_git(repo, *args, **kwargs)
                raise CheckBlocked("connection lost")
            return git(repo, *args, **kwargs)

        with patch("ori.mr.publish.git", side_effect=lose_response):
            with self.assertRaisesRegex(CheckBlocked, "connection lost"):
                publish(self.api, self.plan, **options)
            with self.assertRaisesRegex(CheckBlocked, "already attempted"):
                publish(self.api, self.plan, **options)
            enabled = self.entry
            self.entry = registry.LocalProject(self.repo, autofix=True)
            with (patch.object(self.api, "publication", side_effect=self.published),
                  patch.object(self.api, "post") as write):
                result = verify(self.api, self.plan, attempt)
            write.assert_not_called()
        pushed = self.plan["head"]
        self.assertEqual(result["head"], pushed)
        self.assertIn("topic", result["source_warning"])
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)

        self.entry = enabled
        self.api.diff_refs.return_value[0]["head"] = pushed
        self.pin = self.author.inspect(1)["fix_snapshot"]
        self.commit("repair next failure")
        self.plan = self.candidate()
        self.assertEqual((self.plan["local_tip"], self.plan["source_tip"]), (self.old, pushed))
        self.publish_update()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)

    def revoke_during_readback(self, iid, target_tip):
        with mr_journal.request_lock(self.api.scope, iid, skip_locked=True) as acquired:
            self.assertTrue(acquired)
            self.entry = registry.LocalProject(self.repo, autofix=True)
        return self.published(iid, target_tip)

    def check_revocation_after_push(self):
        self.row["squash_on_merge"] = True
        with (patch.object(self.api, "publication", side_effect=self.revoke_during_readback),
              patch.object(self.api, "post", wraps=self.api.post) as post,
              self.assertRaisesRegex(CheckError, "autofix disabled")):
            self.submit()
        post.assert_not_called()
        self.assertTrue(self.row["squash_on_merge"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])

    def test_revocation_after_manual_push_preserves_squash(self):
        self.prepare_fix()
        self.check_revocation_after_push()

    def test_return_to_draft_during_autofix_readback_preserves_squash(self):
        self.prepare_fix()
        self.row["squash_on_merge"] = True

        def draft(iid, target_tip):
            self.row["draft"] = True
            return self.published(iid, target_tip)

        with (patch.object(self.api, "publication", side_effect=draft),
              patch.object(self.api, "post", wraps=self.api.post) as post,
              self.assertRaisesRegex(CheckError, "returned to draft")):
            self.submit()
        post.assert_not_called()
        self.assertTrue(self.row["squash_on_merge"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])

    def test_revocation_after_scheduled_push_preserves_squash(self):
        db, _ = self.scheduled()
        self.pin = None
        self.check_revocation_after_push()
        self.assertIsNone(author.outcomes(db, 1)[0]["result"])

    def test_revocation_during_readback_keeps_receipt_and_prepared_ref(self):
        db, member = self.scheduled(prepared=True)
        with patch.object(self.api, "publication", side_effect=self.revoke_during_readback):
            result = self.publish(self.plan)
        self.assertEqual(result["status"], "PASS")
        self.assertIn("autofix disabled", result["ref_warning"])
        saved, = author.outcomes(db, 1)
        self.assertEqual((saved["result"], saved["sha"]), ("published", self.plan["head"]))
        self.assertEqual(git(self.repo, "rev-parse", member["prepared_ref"]).stdout.strip(),
                         self.plan["head"])

    def manual_ref(self, previous, *action):
        args = ori_cli.parse_args(["mr", "fix", "prepared", "1", "--fix-snapshot", self.pin,
                                   "--target-tip", self.plan["target_tip"], "--previous", previous,
                                   *action, "--json"])
        with (patch("ori.mr.forge.bind.open_forge",
                    return_value=(SimpleNamespace(name="app"), self.api)),
              patch.object(author, "git", side_effect=self.locked_git)):
            return ori_cli.execute(args)

    def test_manual_candidate_respects_revocation_before_save_and_after_push(self):
        self.prepare_fix()
        head = self.plan["head"]
        ref = self.author.inspect(1)["prepared_ref"]
        enabled = self.entry
        self.entry = registry.LocalProject(self.repo, autofix=True)
        self.assertIn("autofix disabled", self.manual_ref("", "--head", head)["errors"][0])
        self.assertEqual(git(self.repo, "rev-parse", "--verify", "--quiet",
                             ref, check=False).returncode, 1)
        self.entry = enabled
        self.assertEqual(self.manual_ref("", "--head", head)["prepared_ref"], ref)
        with patch.object(self.api, "publication", side_effect=self.revoke_during_readback):
            self.assertEqual(self.submit()["status"], "PASS")
        result = self.manual_ref(head, "--published", head)
        self.assertIn("autofix disabled", result["errors"][0])
        self.assertEqual(git(self.repo, "rev-parse", ref).stdout.strip(), head)

    def test_manual_candidate_never_replaces_or_removes_a_concurrent_update(self):
        self.prepare_fix()
        head = self.plan["head"]
        ref = self.author.inspect(1)["prepared_ref"]
        git(self.repo, "update-ref", ref, self.old, "")
        self.assertEqual(self.manual_ref("", "--head", head)["status"], "BLOCKED")
        self.assertEqual(git(self.repo, "rev-parse", ref).stdout.strip(), self.old)
        self.assertEqual(self.manual_ref(self.old, "--head", head)["status"], "PASS")
        self.publish_update()
        self.assertEqual(self.manual_ref(self.old, "--published", head)["status"], "FAIL")
        self.assertEqual(git(self.repo, "rev-parse", ref).stdout.strip(), head)
        self.assertEqual(self.manual_ref(head, "--published", head)["status"], "PASS")
        self.assertEqual(git(self.repo, "rev-parse", "--verify", "--quiet",
                             ref, check=False).returncode, 1)

    def test_verify_holds_request_lock_when_removing_a_consumed_ref(self):
        _, member = self.scheduled(prepared=True)
        attempt = self.repo.parent / "plan.attempt"
        with (patch.object(self.api, "publication", side_effect=TimeoutError),
              self.assertRaises(TimeoutError)):
            publish(self.api, self.plan, folder=self.repo, attempt=attempt)

        with (patch.object(self.api, "publication", side_effect=self.published),
              patch.object(author, "git", side_effect=self.locked_git)):
            result = verify(self.api, self.plan, attempt)
        self.assertEqual(result["member_result"], "published")
        self.assertEqual(git(self.repo, "rev-parse", "--verify", "--quiet",
                             member["prepared_ref"], check=False).returncode, 1)

    def test_autofix_holds_request_lock_during_squash_update(self):
        self.prepare_fix()
        self.row["squash_on_merge"] = True

        def disable(iid):
            with mr_journal.request_lock(self.api.scope, iid, skip_locked=True) as acquired:
                self.assertFalse(acquired)
            Project.disable_squash(self.api, iid)

        with patch.object(self.api, "disable_squash", side_effect=disable):
            self.publish_update()
        self.assertFalse(self.row["squash_on_merge"])

    def test_scheduled_publication_cannot_move_to_another_local_project(self):
        self.scheduled()
        with self.assertRaisesRegex(CheckError, "active author assignment"):
            self.publish(dict(self.plan, local_project="lib"))
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_scheduled_target_change_preserves_the_original_assignment(self):
        db, member = self.scheduled()
        self.advance_target()
        with self.assertRaisesRegex(CheckError, "remote target moved"):
            self.publish(self.plan)
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)
        self.assertEqual(author.guard(self.api, self.plan)[1], member)
        self.assertIsNone(author.outcomes(db, 1)[0]["result"])

    def test_scheduled_submission_cannot_omit_or_replace_the_guard(self):
        db, member = self.scheduled()
        self.start_review()
        self.notes.append(dict(id=12, author=dict(id=2), body="Wait"))
        with self.assertRaisesRegex(CheckError, "discussions changed"):
            self.publish(self.plan)
        with self.assertRaisesRegex(CheckError, "snapshot changed"):
            self.publish(self.plan, fix_snapshot=self.author.inspect(1)["fix_snapshot"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)
        self.notes.pop()
        self.pin = None
        self.assertEqual(self.publish_update()["member_result"], "published")
        saved, = author.outcomes(db, 1)
        self.assertEqual(saved["sha"], self.plan["head"])
        self.assertIsNone(author.interruption([saved]))

    def test_prepared_ref_preserves_a_concurrent_writer(self):
        db, member = self.scheduled()
        ref = member["prepared_ref"]
        args = SimpleNamespace(iid=1, repo=self.repo, project=None, result="prepared",
                               head=self.plan["head"], reason="parent pending")
        git(self.repo, "update-ref", ref, self.old, "")
        with self.assertRaises(CheckBlocked):
            author.result(db, args)
        self.assertEqual(git(self.repo, "rev-parse", ref).stdout.strip(), self.old)
        self.assertTrue(author.interruption(author.outcomes(db, 1)))
        git(self.repo, "update-ref", "-d", ref, self.old)
        author.result(db, args)
        self.assertEqual(git(self.repo, "rev-parse", ref).stdout.strip(), args.head)
        self.assertEqual(author.outcomes(db, 1)[0]["result"], "prepared")

    def test_scheduled_child_needs_the_confirmed_parent(self):
        db, member = self.scheduled()
        with db:
            db.execute("UPDATE author_work SET pin=json_set(pin, '$.parent', 2)")
            db.execute("INSERT INTO author_work(job,iid,pin) VALUES (1,2,?)",
                       (json.dumps(dict(fix_snapshot="parent")),))
        with self.assertRaisesRegex(CheckError, "parent publication"):
            author.guard(self.api, self.plan)
        with db:
            author.record(db, 1, 2, "published", "moved")
        with self.assertRaisesRegex(CheckError, "original author"):
            author.guard(self.api, self.plan)
        plan_after = dict(self.plan, base="moved", target_tip="moved")
        self.assertEqual(author.guard(self.api, plan_after)[1]["fix_snapshot"],
                         member["fix_snapshot"])

    def test_active_review_still_checks_discussions_draft_and_author(self):
        self.prepare_fix()
        self.start_review()
        self.notes.append(dict(id=12, author=dict(id=2), body="Wait"))
        with self.assertRaisesRegex(CheckError, "discussions changed"):
            self.submit()
        self.notes.pop()
        with patch.dict(self.row, draft=True), self.assertRaisesRegex(CheckError, "ready"):
            self.submit()
        with patch.dict(self.row, author=dict(id=2)), self.assertRaisesRegex(CheckError, "pinned"):
            self.submit()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_saved_fix_survives_review_release_but_not_changed_inputs(self):
        self.prepare_fix()
        self.start_review()
        item = self.author.inspect(1)
        self.assertTrue(item["review_active"])
        ref = item["prepared_ref"]
        git(self.repo, "update-ref", ref, self.plan["head"], "")
        with self.db:
            self.db.execute("UPDATE claims SET token=NULL, expires=0")
        current = self.author.inspect(1)
        self.assertFalse(current["review_active"])
        self.assertEqual(git(self.repo, "rev-parse", current["prepared_ref"]).stdout.strip(),
                         self.plan["head"])
        with (patch.object(self.api, "branch_tip", return_value="new-target"),
              patch.object(self.api, "merge_base", return_value=self.plan["base"])):
            self.assertNotEqual(self.author.inspect(1)["prepared_ref"], ref)
        self.notes.append(dict(id=12, author=dict(id=1), body="More evidence"))
        self.assertNotEqual(self.author.inspect(1)["prepared_ref"], ref)
        with self.assertRaisesRegex(CheckError, "discussions changed"):
            self.submit()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_autofix_cannot_replace_the_request_text(self):
        self.prepare_fix()
        with self.assertRaisesRegex(CheckError, "text changes"):
            self.submit(title="Replacement", description="Updated")
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)
        self.assertEqual((self.row["title"], self.row["description"]), ("Feature", "body"))

    def test_snapshot_cannot_create_or_authorize_a_rewrite(self):
        self.prepare_fix()
        with patch.dict(self.plan, existing=None), self.assertRaisesRegex(CheckError, "existing"):
            self.submit()
        git(self.repo, "reset", "--hard", self.plan["base"])
        self.commit("replacement")
        self.plan = self.candidate()
        with self.assertRaisesRegex(CheckError, "rewrite-from"):
            self.submit()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def advance_target(self):
        git(self.repo, "switch", "develop")
        (self.repo / "parent").touch()
        git(self.repo, "add", "parent")
        git(self.repo, "commit", "-qm", "parent update")
        git(self.repo, "push", "origin", "develop")
        git(self.repo, "switch", "candidate")

    def test_autofix_cannot_push_even_a_fast_forward_missing_the_target_tip(self):
        self.prepare_fix()
        self.advance_target()
        self.plan = self.candidate()
        with self.assertRaisesRegex(CheckError, "rebase"):
            self.submit()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.old)

    def test_review_started_after_preparation_does_not_block_push_or_lose_its_claim(self):
        self.prepare_fix()
        self.start_review()
        before = self.db.execute("SELECT * FROM claims").fetchall()
        self.publish_update()
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])
        self.assertEqual(self.db.execute("SELECT * FROM claims").fetchall(), before)

    def test_rebase_alone_can_update_a_request_without_findings(self):
        self.pin = self.author.inspect(1)["fix_snapshot"]
        self.advance_target()
        self.publish_rebase()
        self.assertEqual(git(self.origin, "rev-list", "--count", "develop..topic").stdout.strip(),
                         "1")

    def test_restacks_use_the_original_source_even_with_a_stale_advertised_diff(self):
        git(self.repo, "config", "rebase.updateRefs", "true")
        self.prepare_fix()
        self.start_review()
        self.advance_target()
        self.thread["outdated"] = True
        self.publish_rebase()
        self.assertTrue(self.author.review_active(1))

    def publish_rebase(self):
        git(self.repo, "rebase", "--no-update-refs", "develop")
        self.assertEqual(git(self.repo, "rev-parse", "topic").stdout.strip(), self.old)
        self.plan = self.candidate()
        self.assertNotEqual(self.plan["base"], self.row["diff_refs"]["base_sha"])
        self.publish_update(rewrite_from=self.old)

    def published(self, iid, target_tip):
        head = git(self.origin, "rev-parse", "topic").stdout.strip()
        self.row.update(sha=head, diff_refs=dict(head_sha=head, base_sha=target_tip))
        return Project.publication(self.api, iid, target_tip)

    def publish_update(self, **kwargs):
        with patch.object(self.api, "publication", side_effect=self.published):
            result = self.submit(**kwargs)
        self.assertEqual(result["action"], "reused")
        self.assertEqual(result["head"], self.plan["head"])
        self.assertEqual(result["base"], self.plan["target_tip"])
        return result


class PublicationTest(PublicationFixture):
    def test_subsequent_publications_never_replace_the_first_chat(self):
        first = ChatRef("editor", "project/topic")
        with patch("ori.agents.chats.current", return_value=first):
            self.publish(self.plan, "Feature", "body")
        self.assertNotIn(first.thread_id, json.dumps(self.api.rows))
        plan = prepare(self.api, "app", "topic", "develop")
        with patch("ori.agents.chats.current", return_value=ChatRef("other", "update")):
            self.publish(plan)
            self.publish(plan)
        with mr_journal.reader("app") as db:
            self.assertEqual(chats.links(db, self.api.scope), {1: first})

    def test_publication_without_a_calling_chat_creates_no_link(self):
        with patch("ori.agents.chats.current", return_value=None):
            self.publish(self.plan, "Feature", "body")
        self.assertFalse(database.path("app").exists())

    def test_local_chat_failure_does_not_invalidate_publication(self):
        with (patch("ori.agents.chats.current", return_value=ChatRef("editor", "local")),
              patch("ori.mr.chats.remember", side_effect=OSError("read-only"))):
            result = self.publish(self.plan, "Feature", "body")
        self.assertEqual(result["status"], "PASS")
        self.assertIn("read-only", result["chat_warning"])

    def test_library_publication_uses_main_and_honors_a_required_report(self):
        self.exercise_publication("lib", "required project checks failed")

    def exercise_publication(self, name, rejection):
        from tests.fixture_projects import fixture

        bind_fixture(self.repo, name)
        for marker in fixture(name).required_files:
            path = self.repo / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        git(self.repo, "add", ".")
        self.commit(name)
        git(self.repo, "push", "origin", "HEAD:main")
        self.commit("patch")
        self.api.project = f"team/{name}"
        self.enterContext(patch("ori.mr.forge.bind.GitLab", return_value=self.api))

        def cli(*args, status="PASS"):
            with patch.object(sys, "stdout", io.StringIO()) as out:
                code = ori_cli.main(["mr", "publish", *args,
                                     "--repo", str(self.repo), "--json"])
            result = json.loads(out.getvalue())
            self.assertEqual(result["status"], status, result)
            self.assertEqual(code, 0 if status == "PASS" else 1)
            return result

        plan = cli("prepare")
        self.assertEqual(plan["target"], "main")
        self.assertEqual(plan["required_check"], "check")
        self.assertEqual(Path(plan["guide"]), Path(__file__).resolve().parents[2]
                         / f"tests/fixtures/{name}/publish.md")
        self.assertEqual(plan["base"], git(self.repo, "rev-parse", "HEAD^").stdout.strip())
        saved = self.repo.parent / "plan.json"
        saved.write_text(json.dumps(plan))
        message = self.repo.parent / "text"
        message.write_text("Library change")
        args = ("submit", "--plan", str(saved), "--title", "fix(codec): correct the result",
                "--description-file", str(message), "--report-dir", str(self.repo))
        with patch("ori.mr.publish.check_report", return_value=dict(status="FAIL", report="x")):
            self.assertIn(rejection, cli(*args, status="FAIL")["errors"][0])
        self.assertFalse(git(self.origin, "branch", "--list", "topic").stdout)
        self.assertFalse(self.api.rows)
        self.assertEqual(cli(*args)["action"], "created")
        saved = self.repo.parent / "reuse.json"
        saved.write_text(json.dumps(cli("prepare")))
        message.unlink()
        result = cli("submit", "--plan", str(saved), "--report-dir", str(self.repo))
        self.assertEqual(result["action"], "reused")
        self.assertEqual(cli("verify", "--plan", str(saved)), result)
        row, = self.api.rows
        self.assertEqual(row["title"], "fix(codec): correct the result")
        self.assertEqual(row["description"], "Library change")
        self.assertEqual(row["target_branch"], "main")
        self.assertEqual(row["sha"], plan["head"])
        self.assertFalse(row["squash_on_merge"] or row["draft"])

    def test_push_cannot_target_another_project(self):
        git(self.repo, "remote", "set-url", "--push", "origin", "git@gitlab.test:team/other")
        with self.assertRaisesRegex(CheckError, "push URL"):
            self.publish(self.plan, "Feature", "Description")
        self.assertFalse(self.api.rows)
        self.assertTrue(self.api.matches_origin("git@gitlab.test:team/app.git"))
        self.assertFalse(self.api.matches_origin("git@other.test:team/app.git"))

    def test_gitlab_title_cannot_set_draft_state(self):
        with self.assertRaisesRegex(CheckError, "draft marker"):
            self.publish(self.plan, "Draft: Feature", "Description")
        self.assertFalse(git(self.origin, "branch", "--list", "topic").stdout)

    def test_refresh_preserves_gitlab_draft_and_uses_the_observed_version(self):
        self.publish(self.plan, "Feature", "Description", draft=True)
        self.api.rows[0]["lock_version"] = 2
        plan = prepare(self.api, "app", "topic", "develop")
        with patch.object(self.api, "post", wraps=self.api.post) as post:
            result = self.publish(plan, "Revised", "New scope")
        post.assert_called_once_with(f"{self.api.mrs}/1", dict(
            title="Draft: Revised", description="New scope", lock_version=2), method="PUT")
        self.assertTrue(result["draft"])
        self.assertTrue(result["title_matches"] and result["description_matches"])

    def test_gitlab_body_refresh_preserves_the_original_draft_marker(self):
        self.publish(self.plan, "Feature", "Description", draft=True)
        row, = self.api.rows
        row["title"] = "[Draft] Feature"
        plan = prepare(self.api, "app", "topic", "develop")
        self.publish(plan, "Feature", "Revised")
        self.assertEqual((row["title"], row["description"]), ("[Draft] Feature", "Revised"))

    def test_create_timeout_then_reuse_preserves_text(self):
        self.api.lose_response = True
        first = self.publish(self.plan, "Feature", "Description")
        self.api.rows[0]["squash_on_merge"] = True
        with self.assertRaisesRegex(CheckError, "changed since preparation"):
            self.publish(self.plan, "Different title", "Replacement")
        updated = prepare(self.api, "app", "topic", "develop")
        second = self.publish(updated)
        self.assertEqual(first["action"], "recovered")
        self.assertTrue(first["title_matches"] and first["description_matches"])
        self.assertEqual(second["action"], "reused")
        self.assertNotIn("title_matches", second)
        self.assertNotIn("description_matches", second)
        self.assertEqual(first["url"], second["url"])
        self.assertEqual(len(self.api.rows), 1)
        self.assertFalse(self.api.rows[0]["squash_on_merge"])
        self.assertFalse(self.api.rows[0]["draft"])
        self.assertEqual(self.api.rows[0]["description"], "Description")
        self.assertEqual(self.api.rows[0]["title"], "Feature")
        self.assertEqual(first["head"], git(self.origin, "rev-parse", "topic").stdout.strip())

    def test_rewrite_requires_a_matching_lease_on_an_existing_request(self):
        old = self.plan["head"]
        with self.assertRaisesRegex(CheckError, "pinned source tip"):
            self.publish(self.plan, "Feature", "body", rewrite_from=old)
        self.publish(self.plan, "Feature", "body")
        git(self.repo, "reset", "--hard", self.plan["base"])
        self.commit("rewritten patch")
        plan = prepare(self.api, "app", "topic", "develop")
        with self.assertRaisesRegex(CheckError, "pinned source tip"):
            self.publish(plan, rewrite_from=plan["head"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), old)
        row = self.api.rows[0]
        row.update(sha=plan["head"], diff_refs=dict(head_sha=plan["head"], base_sha=plan["base"]))
        result = self.publish(plan, rewrite_from=old)
        self.assertEqual(result["action"], "reused")
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), plan["head"])

    def test_snapshot_ancestor_blocks_publication_before_push(self):
        self.commit("Snapshot working tree for local validation")
        self.commit("Fix a failing check")
        with self.assertRaisesRegex(CheckError, "temporary validation snapshot"):
            prepare(self.api, "app", "topic", "develop")
        self.assertFalse(git(self.origin, "branch", "--list", "topic").stdout)

    def test_fork_with_same_branch_and_explicit_draft(self):
        self.api.rows.append(dict(iid=1, source_branch="topic", source_project_id=9))
        self.publish(self.plan, "Feature", "description", draft=True)
        self.assertTrue(self.api.rows[1]["draft"])

    def test_reusing_a_draft_requires_explicit_ready_to_expose_it(self):
        result = self.publish(self.plan, "Feature", "body", draft=True)
        self.assertTrue(result["draft"] and result["title_matches"])
        plan = prepare(self.api, "app", "topic", "develop")
        with patch.object(self.api, "set_draft") as change:
            result = self.publish(plan)
            self.assertTrue(result["draft"])
            change.assert_not_called()
            change.side_effect = lambda iid, draft: self.api.rows[0].update(draft=draft)
            result = self.publish(plan, draft=False)
            change.assert_called_once_with(1, False)
            self.assertFalse(result["draft"])

    def test_verify_gitlab_attempt_only_reads_the_published_request(self):
        attempt = self.repo.parent / "plan.attempt"
        body = self.repo.parent / "body"
        body.write_text("body")
        args = dict(title="Feature", description_file=body, folder=self.repo, attempt=attempt)
        result = publish(self.api, self.plan, **args)
        with patch.object(self.api, "post") as write:
            readback = verify(self.api, self.plan, attempt)
            self.assertEqual(readback["url"], result["url"])
            self.assertEqual(readback["action"], "recovered")
            with self.assertRaisesRegex(CheckBlocked, "already attempted"):
                publish(self.api, self.plan, **args)
            write.assert_not_called()

    def test_existing_mr_is_draft_even_if_diff_refresh_times_out(self):
        self.publish(self.plan, "Feature", "body")
        self.commit("In progress")
        plan = prepare(self.api, "app", "topic", "develop")

        def mark_draft(api, iid, draft):
            before_push = git(self.origin, "rev-parse", "topic").stdout.strip()
            self.assertEqual(before_push, self.plan["head"])
            self.assertEqual((iid, draft), (1, True))
            api.rows[0]["draft"] = True

        with (patch.object(GitLab, "set_draft", autospec=True, side_effect=mark_draft),
              patch("ori.mr.publish.time.monotonic", side_effect=[0, 60]),
              self.assertRaisesRegex(CheckError, "mr/1: expected")):
            self.publish(plan, draft=True)
        self.assertTrue(self.api.rows[0]["draft"])
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), plan["head"])

    def test_unconfirmed_draft_keeps_old_remote_tip(self):
        self.publish(self.plan, "Feature", "body")
        self.commit("In progress")
        plan = prepare(self.api, "app", "topic", "develop")
        with (patch.object(GitLab, "set_draft", autospec=True) as update,
              self.assertRaisesRegex(CheckError, "confirm Draft")):
            self.publish(plan, draft=True)
        update.assert_called_once_with(self.api, 1, True)
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout.strip(), self.plan["head"])

    def test_existing_draft_stays_draft_until_new_diff_is_ready(self):
        self.publish(self.plan, "Feature", "body", draft=True)
        self.commit("Finish the change")
        plan = prepare(self.api, "app", "topic", "develop")
        with (patch.object(GitLab, "set_draft", autospec=True) as update,
              patch("ori.mr.publish.time.monotonic", side_effect=[0, 60]),
              self.assertRaisesRegex(CheckError, "mr/1: expected")):
            self.publish(plan)
        update.assert_not_called()
        self.assertTrue(self.api.rows[0]["draft"])

    def test_report_and_project_conditions_stop_before_push(self):
        failure = {"status": "FAIL", "report": "/log"}
        with patch("ori.mr.publish.check_report", return_value=failure):
            with self.assertRaisesRegex(CheckError, "required project checks failed"):
                self.publish(self.plan, "Title", "body")
        self.api.rows.append(dict(source_branch="topic", source_project_id=7, target_project_id=7,
                                  target_branch="release", web_url="elsewhere"))
        with self.assertRaisesRegex(CheckError, "another target"):
            self.publish(self.plan, "Title", "body")
        self.api.rows.clear()
        self.api.squash_option = "always"
        with self.assertRaisesRegex(CheckError, "squash"):
            self.publish(self.plan, "Title", "body")
        self.assertEqual(git(self.origin, "branch", "--list", "topic").stdout, "")

    def test_retarget_during_gitlink_verification_stops_ready_push(self):
        def retarget(*args):
            self.api.rows.append(dict(
                source_branch="topic", source_project_id=7, target_project_id=7,
                target_branch="release", web_url="elsewhere",
            ))

        with (
            patch("ori.mr.publish.verify_remote_gitlinks", side_effect=retarget),
            self.assertRaisesRegex(CheckError, "another target"),
        ):
            self.publish(self.plan, "Title", "body")
        self.assertEqual(git(self.origin, "branch", "--list", "topic").stdout, "")

    def test_reject_unexpected_gitlab_diff_after_push(self):
        self.publish(self.plan, "Title", "body")
        self.api.rows[0]["diff_refs"]["base_sha"] = "different"
        with patch("ori.mr.publish.time.monotonic", side_effect=[0, 60]):
            with self.assertRaisesRegex(CheckError, "mr/1: expected"):
                self.publish(prepare(self.api, "app", "topic", "develop"))
        self.assertEqual(self.api.rows[0]["description"], "body")

    def test_changed_origin_cannot_enter_the_bound_publication_journal(self):
        git(self.repo, "remote", "set-url", "origin", "https://git.example/team/app")
        registry.register("app", self.repo, "develop")
        git(self.repo, "remote", "set-url", "origin", "https://git.example/other/repo")
        with self.assertRaisesRegex(registry.OwnerMismatch, "another repository"):
            prepare(self.api, "app", "topic", "develop")

    def test_prepare_requires_the_checked_sha_even_when_the_tree_is_unchanged(self):
        checked = self.plan["head"]
        self.assertEqual(prepare(self.api, "app", "topic", "develop", checked)["head"], checked)
        git(self.repo, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "new tip")
        with self.assertRaisesRegex(CheckError, "source branch moved"):
            prepare(self.api, "app", "topic", "develop", checked)


class BranchPublicationTest(PublicationFixture):
    @patch.dict(os.environ, GIT_ALLOW_PROTOCOL="file")
    def test_fetchable_snapshot_ancestor_cannot_be_published(self):
        remote = self.repo.parent / "lib.git"
        git(self.repo, "clone", "--bare", ".", str(remote))
        path = "app/lib"
        git(self.repo, "submodule", "add", "../lib.git", path)
        module = self.repo / path
        for subject in ("Snapshot working tree for local validation", "Fix the module"):
            git(module, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "--allow-empty", "-qm", subject)
        git(module, "push", "origin", "HEAD:refs/heads/pinned")
        git(self.repo, "add", path)
        git(self.repo, "commit", "-qm", "Pin module")
        plan = prepare(self.api, "app", "topic", "develop")
        with self.assertRaisesRegex(CheckError, "temporary validation snapshot .*app/lib"):
            self.publish(plan, "Title", "body")
        self.assertFalse(git(self.origin, "branch", "--list", "topic").stdout)

    @patch.dict(os.environ, GIT_ALLOW_PROTOCOL="file")
    def test_publish_requires_a_fetchable_gitlink_on_the_named_source(self):
        remote = self.repo.parent / "lib.git"
        git(self.repo, "clone", "--bare", ".", str(remote))
        git(self.repo, "submodule", "add", "../lib.git", "app/lib")
        child = self.repo / "app/lib"
        available = git(child, "rev-parse", "HEAD").stdout.strip()
        git(child, "-c", "user.name=Author", "-c", "user.email=a@example.org",
            "commit", "--allow-empty", "-qm", "unpublished")
        oid = git(child, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "add", "app/lib")
        git(self.repo, "commit", "-qm", "pin module")
        first = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(child, "checkout", "--detach", available)
        git(self.repo, "add", "app/lib")
        git(self.repo, "commit", "-qm", "return to available module")
        git(self.repo, "submodule", "deinit", "-f", "--all")
        git(self.repo, "switch", "develop")
        self.api.repo = self.repo / "scripts"
        self.api.repo.mkdir()
        plan = prepare(self.api, "app", "topic", "develop")
        with self.assertRaisesRegex(CheckBlocked, f"{first}: .*app/lib at {oid}"):
            self.publish(plan, "Title", "description")
        self.assertEqual(self.api.rows, [])
        self.assertEqual(git(self.origin, "branch", "--list", "topic").stdout, "")
        git(self.repo, "--git-dir=.git/modules/app/lib", "--work-tree=.",
            "push", str(remote), f"{oid}:refs/heads/available")
        self.assertEqual(self.publish(plan, "Title", "body")["head"], plan["head"])

    @patch.dict(os.environ, GIT_ALLOW_PROTOCOL="file")
    def test_each_patch_uses_its_own_submodule_url(self):
        remote = self.repo.parent / "module.git"
        other = self.repo.parent / "other.git"
        git(self.repo, "clone", "--bare", ".", str(remote))
        git(self.repo, "init", "--bare", str(other))
        path = "app/lib"
        git(self.repo, "submodule", "add", "../module.git", path)
        git(self.repo, "commit", "-qm", "add available module")
        for url in ("../other.git", "../module.git"):
            git(self.repo, "submodule", "set-url", path, url)
            git(self.repo, "commit", "-qam", "change the module remote")
        plan = prepare(self.api, "app", "topic", "develop")
        with self.assertRaisesRegex(CheckBlocked, "cannot obtain submodule"):
            self.publish(plan, "Title", "description")
        self.assertEqual(git(self.origin, "branch", "--list", "topic").stdout, "")
        git(remote, "push", str(other), "refs/heads/topic:refs/heads/topic")
        with patch("ori.mr.publish.verify_commit_gitlinks",
                   wraps=verify_commit_gitlinks) as verify:
            self.publish(plan, "Title", "description")
            self.assertEqual(verify.call_count, 2)

    def test_validate_base_and_tip_again_before_push(self):
        self.commit("additional change")
        with self.assertRaisesRegex(CheckError, "source branch moved"):
            self.publish(self.plan, "Title", "body")
        plan = prepare(self.api, "app", "topic", "develop")
        git(self.repo, "push", "origin", f"{self.plan['head']}:develop")
        with self.assertRaisesRegex(CheckError, "merge base changed"):
            self.publish(plan, "Title", "body")
        self.assertEqual(git(self.origin, "branch", "--list", "topic").stdout, "")

    def test_divergent_remote_source_is_preserved(self):
        self.commit("remote only")
        git(self.repo, "push", "origin", "topic")
        remote = git(self.origin, "rev-parse", "topic").stdout
        git(self.repo, "reset", "--hard", self.plan["head"])
        with self.assertRaises(CheckBlocked):
            self.publish(self.plan, "Title", "body")
        self.assertEqual(git(self.origin, "rev-parse", "topic").stdout, remote)
        self.assertEqual(self.api.rows, [])
