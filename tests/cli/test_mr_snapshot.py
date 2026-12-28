"""Run the same branch, diff and CI changes through both review adapters."""

import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from ori.common.git import CheckError
from ori.mr.forge.gitlab import GitLab
from ori.mr.model import digest
from ori.mr.publish import read_pinned_mr, source_mr
from ori.mr.review.plan import classify
from ori.mr.review.session import Review
from tests.cli.test_mr_github import MESSAGES, Fixture


class GitLabFixture(GitLab):
    project = "group/driver"
    project_id = 10
    host = "lab"
    mrs = "/projects/10/merge_requests"
    scope = "gitlab/lab/10/1"
    user_id = 1
    squash_option = "default_off"
    source_id = 42

    def __init__(self):
        self.merge_bases = {}
        self.tip = self.start = "tip"
        self.base = "base"
        self.number = 1
        self.parents = ["tip", "head"]
        self.pipeline = dict(sha="head", status="success")

    def read_api(self, path, *, variables=None):
        assert path == "graphql"
        node = dict(iid="1", title="Fix", webUrl="mr", draft=False,
                    createdAt="2026-01-01T03:00:00+03:00",
                    author=dict(id="gid://gitlab/User/2"),
                    sourceProject=dict(id="gid://gitlab/Project/42"),
                    targetProject=dict(id="gid://gitlab/Project/10"),
                    sourceBranch="topic", targetBranch="release/stable", diffHeadSha="head",
                    diffRefs=dict(baseSha=self.base, startSha=self.start, headSha="head"),
                    headPipeline=None,
                    approvedBy=dict(nodes=[]))
        rows = dict(nodes=[node], pageInfo=dict(hasNextPage=False))
        repo = dict(id="gid://gitlab/Project/10", fullPath=self.project, mergeRequests=rows)
        return dict(data=dict(currentUser=dict(id="gid://gitlab/User/1"), project=repo))

    def get(self, path, **params):
        if path == self.mrs:
            return [self.get(self.mrs + "/1")]
        if path == self.mrs + "/1":
            return dict(
                iid=1, title="Fix", web_url="mr", author=dict(id=2), draft=False, state="opened",
                source_project_id=self.source_id, target_project_id=10, source_branch="topic",
                squash_on_merge=False, description="intent",
                target_branch="release/stable", sha="head", head_pipeline=self.pipeline,
                diff_refs=dict(base_sha=self.base, start_sha=self.start, head_sha="head"),
            )
        if path == self.mrs + "/1/versions":
            return [dict(id=self.number, base_commit_sha=self.base, start_commit_sha=self.start,
                         head_commit_sha="head")]
        if path == self.mrs + "/1/discussions":
            return []
        if path == "/projects/10/repository/branches/release%2Fstable":
            return dict(name="release/stable", commit=dict(id=self.tip))
        if path == "/projects/10/repository/commits/synthetic":
            return dict(parent_ids=self.parents)
        if path == f"/projects/10/repository/merge_base?refs[]={self.tip}&refs[]=head":
            return dict(id="changed" if self.tip == "diverged" else "base")
        raise AssertionError(path)


class GitHubFixture(Fixture):
    def api(self, path, **kwargs):
        if path.endswith("/compare/diverged...head?per_page=1"):
            return dict(merge_base_commit=dict(sha="changed"))
        return super().api(path, **kwargs)


class SnapshotTest(unittest.TestCase):
    def test_publication_requires_one_request_in_the_bound_repository(self):
        github = GitHubFixture()
        github.target["id"] = 10
        github.pr["head"]["repo"]["id"] = 42
        gitlab = GitLabFixture()
        for api, target in ((gitlab, "release/stable"), (github, "master")):
            plan = dict(project_id=10, source="topic", target=target, target_tip="tip",
                        base="base", head="head")
            self.assertIsNone(source_mr(api, "topic", target))
            with self.assertRaisesRegex(CheckError, "changed project"):
                read_pinned_mr(api, 1, plan)
            if api is github:
                github.pr["head"]["repo"] = github.target
            else:
                gitlab.source_id = 10
            row = source_mr(api, "topic", target)
            self.assertEqual(row["iid"], 1)
            self.assertEqual(read_pinned_mr(api, 1, plan)["description"], "intent")
            with (patch.object(api, "source_requests", return_value=[row, row]),
                  self.assertRaisesRegex(CheckError, "multiple open")):
                source_mr(api, "topic", target)
            with self.assertRaisesRegex(CheckError, "another target"):
                source_mr(api, "topic", "release/other")

    def test_target_movement_refreshes_merge_evidence_and_keeps_review(self):
        for api in (GitLabFixture(), GitHubFixture()):
            before = api.review_snapshot(1)
            self.assertTrue(before["ci"]["current"])
            api.tip = "advanced"
            api.parents = ["advanced", "head"]
            api.pipeline = dict(sha="synthetic", status="success", source="merge_request_event")
            after = api.review_snapshot(1)
            self.assertEqual(after["target_tip"], "advanced")
            self.assertEqual(after["version"], before["version"])
            self.assertEqual(after["synthetic_ci"]["state"], "passed")
            self.assertFalse(after["synthetic_ci"]["current"])
            self.assertEqual(after["synthetic_ci"]["parents"], api.parents)
            self.assertEqual(after["ci"]["current"], after["ci"]["commit"] == "head")
            api.parents = ["tip", "head"]
            stale = api.review_snapshot(1)["synthetic_ci"]
            self.assertEqual((stale["state"], stale["error"]), ("unknown", "unexpected parents"))

    def test_changed_merge_base_waits_for_matching_patch_and_invalidates_claim(self):
        for api in (GitLabFixture(), GitHubFixture()):
            with closing(sqlite3.connect(":memory:")) as db:
                monitor = Review(api, db, MESSAGES)
                claim = monitor.start(1)
                api.tip = "diverged"
                self.assertEqual(monitor.show(1)["reason"], "in_progress")
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    monitor.show(1, claim["token"])
                monitor.release(1, claim["token"])
                self.assertEqual(monitor.start(1)["reason"], "diff_pending")
                if isinstance(api, GitLabFixture):
                    api.start, api.base = "diverged", "changed"
                    api.number += 1
                else:
                    api.pr["base"]["sha"] = "diverged"
                item = api.pin_revision(1)
                last = dict(kind="reviewed", version=claim["version"])
                decision = classify(item, last, None, review_existing=True,
                                    include_own=True, user_id=1, now=0)
                self.assertEqual(item["version"]["base"], "changed")
                self.assertEqual(decision["action"], "incremental_review")

    def test_inconsistent_inventory_is_never_claimed(self):
        for api in (GitLabFixture(), GitHubFixture()):
            api.tip = "advanced"
            with (patch.object(api, "branch_tip", side_effect=["tip", api.tip]),
                  self.assertRaisesRegex(ValueError, "changed during inventory")):
                api.discussion_snapshot(1)

    def test_gitlab_diff_refresh_keeps_the_claim_and_completion_identity(self):
        api = GitLabFixture()
        with closing(sqlite3.connect(":memory:")) as db:
            monitor = Review(api, db, MESSAGES)
            claim = monitor.start(1)
            api.tip = api.start = "advanced"
            api.number = 2
            updated = monitor.show(1, claim["token"])
            self.assertEqual(updated["diff"]["start"], "advanced")
            self.assertEqual(updated["diff"]["id"], 2)
            self.assertEqual(updated["version"], claim["version"])
            fields = {k: v for k, v in updated["version"].items() if k != "id"}
            self.assertEqual(set(fields), {"source_repository", "target_repository",
                                           "source_branch", "target_branch", "base", "head"})
            self.assertEqual(digest(fields), claim["version"]["id"])
            api.number = 1
            with self.assertRaisesRegex(ValueError, "version changed"):
                monitor.show(1, claim["token"])
            api.number = 2
            monitor.release(1, claim["token"])
            with db:
                monitor.state.save(claim, "reviewed")
            result = classify(api.pin_revision(1), monitor.state.checkpoint(1), None,
                              review_existing=True, include_own=True, user_id=1, now=0)
            self.assertEqual(result["reason"], "reviewed")
            with db:
                monitor.state.save(updated, "reviewed")
            api.number = 1
            with self.assertRaisesRegex(ValueError, "newer checkpoint"):
                monitor.start(1, again=True)
