"""Exercise disposable observations separately from authoritative live actions."""

import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ori.common.git import git
from ori.mr.forge.bind import client
from ori.mr.inventory import MAX_AGE, Inventory, age, collect, fetch
from ori.mr.monitor import Monitor
from ori.mr.review.session import Review
from ori.mr.threads import completion_marker
from ori.project.registry import LocalProject
from tests.cli.mr_database import journal
from tests.cli.test_mr_github import MESSAGES, VIEWER, Fixture, page
from tests.cli.test_mr_monitor import FakeGitLab, note, version
from tests.cli.test_mr_snapshot import GitLabFixture
from tests.fixture_projects import fixture


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", XDG_CACHE_HOME=str(self.home / "cache"),
                                     XDG_STATE_HOME=str(self.home / "state")))
        git(self.home, "init", "-q")
        self.cache = Inventory(self.home, fixture("app"))
        self.api = FakeGitLab()
        self.item = self.api.add(1)
        self.client = self.enterContext(patch("ori.mr.forge.bind.client", return_value=self.api))

    def test_only_unscoped_inventory_skips_standalone_audit_checkouts(self):
        entries = {"sample": LocalProject(self.home, ref="stable")}
        self.assertEqual(list(collect(entries)), [])
        self.assertEqual(list(collect(entries, local=True)), [])
        for options in (dict(required=True), dict(queue=True)):
            with self.subTest(options=options):
                name, result, error = next(collect(entries, **options))
                self.assertEqual(name, "sample")
                self.assertIsNone(result)
                self.assertIn("does not support review", error)
        for policy in (dict(autofix=True), dict(review="all")):
            entry = LocalProject(self.home, **policy)
            self.assertIn("expected harness.project", next(collect({"sample": entry}))[2])
        git(self.home, "config", "harness.branchPrefix", "dev")
        self.assertIn("expected harness.project", next(collect(entries))[2])
        self.client.assert_not_called()

    def test_linked_worktree_uses_the_registered_inventory(self):
        git(self.home, "-c", "user.name=Test", "-c", "user.email=t@example.org",
            "commit", "--allow-empty", "-qm", "base")
        linked = self.home / "linked"
        git(self.home, "worktree", "add", "--detach", str(linked))
        snapshot = Inventory(linked, fixture("app")).load(everyone=True)
        self.assertEqual(self.cache.read(), snapshot)

    def test_views_are_local_until_explicit_refresh_even_when_stale(self):
        with patch("ori.mr.inventory.time.time", return_value=100):
            initial = self.cache.load(everyone=True)
        self.api.add(2)
        self.assertEqual(self.cache.load(everyone=False), initial)
        self.client.assert_called_once()
        self.assertTrue(age(initial)["stale"])
        current = self.cache.load(everyone=True, refresh=True)
        self.assertEqual(len(current["requests"]), 2)
        self.assertFalse(age(current)["stale"])
        self.assertFalse((self.home / "state").exists())

    def test_cache_is_disposable_and_isolated_by_project(self):
        other = Inventory(self.home, fixture("lib"))
        cache = self.home / "cache/ori/cache/projects"
        self.assertEqual(self.cache.path, cache / "app/inventory.sqlite3")
        self.assertEqual(other.path, cache / "lib/inventory.sqlite3")
        self.assertIsNone(self.cache.read())
        self.assertFalse(cache.exists())
        self.cache.load(everyone=True)
        self.assertIsNone(other.read())
        saved = other.load(everyone=True)
        self.cache.path.unlink()
        self.assertIsNone(self.cache.read())
        self.assertEqual(other.read(), saved)
        self.assertFalse((self.home / "state").exists())

    def test_failed_refresh_retains_the_original_time_and_recovers(self):
        before = self.cache.load(everyone=True)
        with patch.object(self.api, "list_open", side_effect=OSError("offline")):
            after = self.cache.load(everyone=True, refresh=True)
            self.assertEqual(after, dict(before, error="offline"))
            self.assertTrue(age(after)["stale"])
            self.assertEqual(self.cache.read(), after)
            with self.assertRaisesRegex(OSError, "offline"):
                self.cache.load(everyone=True, worker=self.api)
        self.assertFalse(age(self.cache.load(everyone=True, worker=self.api))["stale"])

    def test_coverage_account_and_origin_are_checked(self):
        self.assertFalse(self.cache.load(everyone=False)["requests"])
        self.assertEqual(len(self.cache.load(everyone=True)["requests"]), 1)
        self.api.scope = "gitlab/host/10/42"
        self.api.user_id = 42
        with (patch.object(self.api, "list_open", side_effect=OSError("offline")),
              self.assertRaises(OSError)):
            self.cache.load(everyone=True, refresh=True)
        self.assertEqual(self.cache.load(everyone=True, worker=self.api)["user_id"], 42)
        git(self.home, "remote", "add", "origin", "host:other")
        other = Inventory(self.home, fixture("app"))
        self.assertIsNone(other.read())

    def test_concurrent_refreshes_share_one_remote_read(self):
        barrier = threading.Barrier(2)
        read = self.cache.read
        local = threading.local()

        def concurrent_read():
            data = read()
            if not getattr(local, "started", False):
                local.started = True
                barrier.wait(timeout=10)
            return data

        with (patch.object(self.cache, "read", side_effect=concurrent_read),
              ThreadPoolExecutor(2) as pool):
            jobs = [pool.submit(self.cache.load, everyone=True, refresh=True) for _ in range(2)]
            self.assertEqual(jobs[0].result(), jobs[1].result())
        self.client.assert_called_once()

    def test_claim_checks_the_live_revision_and_reuses_only_recent_lists(self):
        with journal() as db:
            monitor = Monitor(Review(self.api, db, MESSAGES))
            monitor.scan(summary=True)
            self.cache.load(everyone=True)
            self.item["version"] = version(21, head="new")
            with patch.object(self.api, "list_open", side_effect=AssertionError):
                result = monitor.take_next(cache=self.cache, review_existing=True)
                self.assertEqual(result["version"]["head"], "new")
            self.api.add(2)
            now = self.cache.read()["updated_at"] + MAX_AGE
            with patch("ori.mr.inventory.time.time", return_value=now):
                self.assertEqual(monitor.take_next(cache=self.cache)["iid"], 2)

    def test_only_compact_facts_and_exact_markers_survive(self):
        marker = completion_marker(self.item["version"])
        checks = dict(commit="b", state="failed", url="pipeline", current=True)
        self.item.update(description="private", ci=dict(checks, evidence=["private"]), discussions=[
            dict(id="a", status="open", notes=[note(1, 1, body="private")]),
            dict(id="b", status="comment", notes=[note(2, 1, body="private\n" + marker)]),
        ])
        result = self.cache.load(everyone=True)
        self.assertNotIn("private", json.dumps(self.cache.read()))
        self.assertEqual(self.cache.read()["requests"][0]["ci"], checks)
        finding, receipt = result["requests"][0]["discussions"]
        self.assertTrue(finding["fingerprint"])
        self.assertEqual(receipt["notes"][0]["body"], marker)

    def test_github_rollups_use_the_listed_commits_without_job_reads(self):
        api = Fixture()
        query = api.graphql
        head = dict(oid="head", statusCheckRollup=dict(state="FAILURE"))
        merge = dict(oid="merge", statusCheckRollup=dict(state="SUCCESS"),
                     parents=page([dict(oid="tip"), dict(oid="head")]))

        def response(document, variables):
            result = query(document, variables)
            if "query OpenRequests" in document or "query StackMember" in document:
                self.assertIn("createdAt", document)
                self.assertIn("statusCheckRollup", document)
                self.assertIn("potentialMergeCommit", document)
                repo = result["data"]["repository"]
                pr = repo.get("pullRequest") or repo["pullRequests"]["nodes"][0]
                pr.update(commits=page([dict(commit=head)]), potentialMergeCommit=merge)
            return result

        with (patch.object(api, "graphql", side_effect=response),
              patch.object(api, "commit_checks", side_effect=AssertionError),
              patch.object(api, "parents_of", side_effect=AssertionError)):
            before = fetch(api, "app", everyone=True)
            row, = before["requests"]
            self.assertEqual(row["created_at"], "2026-02-01T10:00:00Z")
            self.assertEqual(row["ci"], dict(
                commit="head", state="failed", current=True,
                url="https://github.com/example/driver/commit/head/checks",
            ))
            self.assertEqual(row["synthetic_ci"]["state"], "passed")
            self.assertEqual(row["synthetic_ci"]["parents"], ["tip", "head"])
            self.assertFalse(row["synthetic_ci"]["current"])
            member = api.author_snapshot(1)
            for key in ("ci", "synthetic_ci", "version", "target_tip"):
                self.assertEqual(member[key], row[key])
            head.update(oid="older", statusCheckRollup=dict(state="SUCCESS"))
            api.tip = "advanced"
            row, = fetch(api, "app", everyone=True, previous=before)["requests"]
            self.assertFalse(row["ci"]["current"])
            self.assertEqual(row["synthetic_ci"]["state"], "unknown")
            self.assertIsNone(row["synthetic_ci"]["url"])
            head.update(oid="head", statusCheckRollup=None)
            merge["statusCheckRollup"] = None
            row, = fetch(api, "app", everyone=True)["requests"]
            self.assertIsNone(row["ci"])
            self.assertIsNone(row["synthetic_ci"])

    def test_gitlab_refreshes_pipeline_on_unchanged_head_and_checks_merge_parents(self):
        api = GitLabFixture()
        response = api.read_api("graphql")
        node, = response["data"]["project"]["mergeRequests"]["nodes"]
        pipeline = dict(sha="head", status="RUNNING", path="/group/driver/-/pipelines/1",
                        mergeRequestEventType="DETACHED")
        node["headPipeline"] = pipeline
        with (patch.object(api, "read_api", return_value=response),
              patch.object(api, "parents_of", wraps=api.parents_of) as parents):
            before = fetch(api, "app", everyone=True)
            self.assertEqual(before["requests"][0]["created_at"], "2026-01-01T03:00:00+03:00")
            self.assertEqual(before["requests"][0]["ci"], dict(
                commit="head", current=True, state="running",
                url="https://lab/group/driver/-/pipelines/1",
            ))
            pipeline["status"] = "SUCCESS"
            row, = fetch(api, "app", everyone=True, previous=before)["requests"]
            self.assertEqual(row["ci"]["state"], "passed")
            pipeline["sha"] = "old"
            row, = fetch(api, "app", everyone=True)["requests"]
            self.assertFalse(row["ci"]["current"])
            parents.assert_not_called()
            pipeline.update(sha="synthetic", mergeRequestEventType="MERGED_RESULT")
            row, = fetch(api, "app", everyone=True)["requests"]
            parents.assert_called_once_with("synthetic")
            self.assertIsNone(row["ci"])
            self.assertEqual(row["synthetic_ci"]["state"], "passed")
            parents.side_effect = OSError("private")
            row, = fetch(api, "app", everyone=True)["requests"]
            self.assertEqual(row["synthetic_ci"]["state"], "unknown")
            self.assertNotIn("private", json.dumps(row))
            self.assertEqual(row["version"]["head"], "head")

    def test_github_batches_prs_and_shares_target_ref(self):
        api = Fixture()
        row, = api.list_open()
        prs = [dict(row, iid=n) for n in (1, 2)]

        def response(document, variables):
            for n in (1, 2):
                self.assertIn(f"pr{n}: pullRequest(number:{n})", document)
            approval = dict(id="review", state="APPROVED", author=dict(id=VIEWER["node_id"]))
            pr = dict(headRefOid="head", headRefName="topic", baseRefName="master",
                      comments=page([]), reviews=page([approval]), reviewThreads=page([]))
            return dict(data=dict(repository=dict(pr1=dict(pr, number=1),
                                                  pr2=dict(pr, number=2, headRefOid="moved"))))

        with (patch.object(api, "list_open", return_value=prs),
              patch.object(api, "graphql", side_effect=response) as graphql,
              patch.object(api, "branch_tip", side_effect=AssertionError),
              patch.object(api, "compare", wraps=api.compare) as compare,
              patch.object(api, "read", side_effect=AssertionError)):
            first, moved = fetch(api, "app", everyone=True)["requests"]
        self.assertTrue(first["approved"])
        self.assertIn("changed", moved["error"])
        graphql.assert_called_once()
        compare.assert_called_once_with("tip", "head")

    def test_truncated_github_feedback_loads_the_complete_history(self):
        api = Fixture()
        query = api.graphql

        def truncated(document, variables):
            response = query(document, variables)
            if "fragment Inventory" in document:
                response["data"]["repository"]["pr1"]["reviews"] = page([], "more")
            return response

        with (patch.object(api, "graphql", side_effect=truncated),
              patch.object(api, "discussions", return_value=[]) as complete):
            row, = fetch(api, "app", everyone=True)["requests"]
        self.assertNotIn("error", row)
        complete.assert_called_once_with(1)

    def test_inventory_connection_reads_identity_with_the_first_page(self):
        git(self.home, "remote", "add", "origin", "https://lab/group/driver.git")
        for name, calls in (("app", "read_api"), ("driver", "api")):
            with self.subTest(name=name):
                project = fixture(name)
                with patch("ori.mr.forge.gitlab.shutil.which", return_value="glab"):
                    api = client(self.home, project, inventory=True)
                if name == "app":
                    result = GitLabFixture().read_api("graphql")
                    result["data"]["project"]["mergeRequests"]["nodes"] = []
                else:
                    repo = dict(id="target", nameWithOwner="example/driver", pullRequests=page([]))
                    result = dict(data=dict(viewer=dict(id="me"), repository=repo))
                with patch.object(api, calls, return_value=result) as remote:
                    listing = fetch(api, "app", everyone=True)
                self.assertEqual(listing["requests"], [])
                self.assertTrue(listing["scope"])
                remote.assert_called_once()
                self.assertEqual(remote.call_args.args[0], "graphql")

    def test_gitlab_listing_repeats_the_same_query_after_timeout(self):
        git(self.home, "remote", "add", "origin", "https://lab/group/driver.git")
        with patch("ori.mr.forge.gitlab.shutil.which", return_value="glab"):
            api = client(self.home, fixture("app"), inventory=True)
        page = GitLabFixture().read_api("graphql")
        timeout = subprocess.TimeoutExpired("glab", 30)
        with (patch("ori.mr.forge.reads.time.sleep") as delay,
              patch("ori.mr.forge.gitlab.subprocess.check_output",
                    side_effect=[timeout, json.dumps(page).encode()]) as cli):
            row, = api.list_open()
        self.assertEqual(row["iid"], 1)
        first, second = cli.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(first.args[0][-4:], ["POST", "graphql", "--input", "-"])
        payload = json.loads(first.kwargs["input"])
        self.assertIn("query Inventory", payload["query"])
        self.assertIn("headPipeline", payload["query"])
        self.assertIn("createdAt", payload["query"])
        self.assertEqual(payload["variables"], dict(path="group/driver", after=None))
        delay.assert_called_once()

    def test_listing_rejects_repeated_pages_and_account_changes(self):
        api = Fixture()
        first = api.graphql("query OpenRequests", {})
        listing = first["data"]["repository"]["pullRequests"]
        listing["pageInfo"].update(hasNextPage=True, endCursor="next")
        second = api.graphql("query OpenRequests", {})
        with patch.object(api, "graphql", side_effect=[first, second]):
            with self.assertRaisesRegex(ValueError, "duplicate request"):
                api.list_open()
        second["data"]["viewer"]["id"] = "another"
        with patch.object(api, "graphql", side_effect=[first, second]):
            with self.assertRaisesRegex(ValueError, "account changed"):
                api.list_open()

    def test_github_checks_both_bases_in_parallel_before_crediting_the_diff(self):
        api = Fixture()
        api.tip = "advanced"
        barrier = threading.Barrier(2)

        def compare(tip, head):
            self.assertEqual(head, "head")
            barrier.wait(timeout=5)
            return "different" if tip == "advanced" else "base"

        with patch.object(api, "compare", side_effect=compare) as read:
            row, = fetch(api, "app", everyone=True)["requests"]
        self.assertNotIn("error", row)
        self.assertIsNone(row["version"])
        self.assertEqual(read.call_count, 2)

    def test_unchanged_pair_reuses_only_the_base_and_keeps_live_review_independent(self):
        api = Fixture()
        before = fetch(api, "app", everyone=True)
        with (patch.object(api, "compare", wraps=api.compare) as compare,
              patch.object(api, "feedback", wraps=api.feedback) as feedback):
            after = fetch(api, "app", everyone=True, previous=before)
            self.assertEqual(after["requests"], before["requests"])
            feedback.assert_called_once()
            compare.assert_not_called()
            api.pin_revision(1)
            compare.assert_called_once_with("tip", "head")
            compare.reset_mock()
            fetch(api, "app", everyone=True, previous=dict(before, scope="other"))
            compare.assert_called_once_with("tip", "head")
            compare.reset_mock()
            api.pr["head"]["sha"] = "changed"
            fetch(api, "app", everyone=True, previous=before)
            compare.assert_called_once_with("tip", "changed")

    def test_gitlab_refresh_observes_new_approvals_and_changed_target(self):
        api = GitLabFixture()
        api.tip = "advanced"
        first = fetch(api, "app", everyone=True)
        response = api.read_api("graphql")
        node, = response["data"]["project"]["mergeRequests"]["nodes"]
        node["approvedBy"]["nodes"].append(dict(id="gid://gitlab/User/1"))
        with (patch.object(api, "read_api", return_value=response),
              patch.object(api, "compare", wraps=api.compare) as compare,
              patch.object(api, "discussions", wraps=api.discussions) as notes):
            row, = fetch(api, "app", everyone=True, previous=first)["requests"]
            self.assertFalse(first["requests"][0]["approved"])
            self.assertTrue(row["approved"])
            notes.assert_called_once_with(1)
            compare.assert_not_called()
            api.tip = "diverged"
            row, = fetch(api, "app", everyone=True, previous=first)["requests"]
            self.assertIsNone(row["version"])
            compare.assert_called_once_with("diverged", "head")

    def test_gitlab_requires_the_current_diff_version_and_keeps_approval_failures_local(self):
        api = GitLabFixture()
        response = api.read_api("graphql")
        node, = response["data"]["project"]["mergeRequests"]["nodes"]
        node.update(approvedBy=None, diffHeadSha="moved")
        with patch.object(api, "read_api", return_value=response):
            row, = fetch(api, "app", everyone=True)["requests"]
        self.assertIsNone(row["version"])
        self.assertIsNone(row["approved"])
        self.assertIn("approvals", row["warning"])
        node["approvedBy"] = dict(nodes=[dict(id=None)])
        with patch.object(api, "read_api", return_value=response):
            row, = fetch(api, "app", everyone=True)["requests"]
        self.assertIsNone(row["approved"])
        self.assertIn("invalid GitLab User ID", row["warning"])
