"""Drive the review journal against offline GitHub REST and GraphQL documents."""

import json
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from ori.mr.fix import Author
from ori.mr.forge.bind import review_messages
from ori.mr.forge.github import GitHub
from ori.mr.forge.github_threads import REPLIES, RESOLVE, THREADS
from ori.mr.review import publication
from ori.mr.review.session import Review
from tests.fixture_projects import fixture

MESSAGES = review_messages(fixture("driver"))
VIEWER = dict(login="reviewer", node_id="viewer")
OTHER = dict(login="author", node_id="author")
FINDING = dict(attribution="introduced", priority="high", body="A stale read can escape.")
INLINE = dict(finding=FINDING, anchor=dict(path="old.c", side="old", quote="old"))


def page(rows, cursor=None):
    return dict(nodes=rows, pageInfo=dict(endCursor=cursor, hasNextPage=bool(cursor)))


class Fixture(GitHub):
    def __init__(self, repo=Path("."), project="example/driver"):
        self.target = dict(full_name=project, node_id="project")
        self.pr = dict(
            number=1, title="Fix", body="intent", user=OTHER, draft=False, state="open", labels=[],
            html_url="pr", changed_files=1, merge_commit_sha="synthetic",
            base=dict(repo=self.target, sha="tip", ref="master"),
            head=dict(repo=dict(full_name="contributor/driver"), sha="head", ref="topic"),
        )
        self.reviews, self.comments, self.issues, self.writes = [], [], [], []
        self.resolved = self.outdated = self.lose_response = False
        self.next_issue = 20
        self.tip = "tip"
        self.parents = ["tip", "head"]
        super().__init__(repo, project)

    def api(self, path, *, payload=None, paginate=False, method="POST"):
        if path == self.prefix:
            return self.target
        if path == "user":
            return VIEWER
        if path == "graphql":
            return self.graphql(payload["query"], payload["variables"])
        path = path.removeprefix(self.prefix + "/").split("?")[0]
        if paginate:
            if path.endswith("/check-runs"):
                sha = path.split("/")[1]
                result = "success" if sha == "synthetic" else "failure"
                check = dict(head_sha=sha, conclusion=result, name="build", html_url="logs")
                return [dict(check_runs=[check])]
            if path.endswith("/statuses"):
                return [[]]
            if path == "actions/runs":
                return [dict(workflow_runs=[])]
            rows = {
                "pulls": [self.pr], "pulls/1/reviews": self.reviews,
                "pulls/1/comments": self.comments, "issues/1/comments": self.issues,
                "pulls/1/files": [dict(filename="new.c", previous_filename="old.c",
                                       patch="@@ -1 +1 @@\n-old\n+new\n", status="renamed")],
            }[path]
            return [rows[:1], rows[1:]]
        if path == "pulls/1" and payload is None:
            return self.pr
        if path == "git/ref/heads/master":
            return dict(ref="refs/heads/master", object=dict(type="commit", sha=self.tip))
        if path.startswith("compare/"):
            return dict(merge_base_commit=dict(sha="base"))
        if path == "git/commits/synthetic":
            return dict(parents=[dict(sha=sha) for sha in self.parents])
        self.writes.append((path, payload))
        if path == "pulls/1/comments":
            assert method == "POST"
            number = len(self.comments)
            self.comments.append(dict(
                id=10 + number, node_id=f"root{number}", user=VIEWER,
                pull_request_review_id=9 + number,
                created_at="now", updated_at="now", original_commit_id=payload["commit_id"],
                html_url="comment", original_line=payload.get("line"), **payload,
            ))
            if self.lose_response:
                raise TimeoutError
            return self.comments[-1]
        if path == "issues/1/comments":
            assert method == "POST"
            row = dict(id=self.next_issue, node_id=f"issue-{self.next_issue}", user=VIEWER,
                       html_url="note", **payload)
            self.next_issue += 1
            self.issues.append(row)
            if self.lose_response:
                raise TimeoutError
            return self.issues[-1]
        if path.startswith("issues/comments/"):
            row = next(r for r in self.issues if r["id"] == int(path.split("/")[-1]))
            if method == "DELETE":
                self.issues.remove(row)
                return
            assert method == "PATCH"
            row.update(payload)
            return row
        if path == "pulls/1/comments/10/replies":
            row = dict(self.comments[0], id=11, node_id="reply", in_reply_to_id=10, **payload)
            self.comments.append(row)
            return row
        raise AssertionError(path)

    def graphql(self, document, variables):
        if "query OpenRequests" in document or "query StackMember" in document:
            pr = self.pr
            node = dict(iid=pr["number"], title=pr["title"], url=pr["html_url"],
                        isDraft=pr["draft"], headRefOid=pr["head"]["sha"],
                        createdAt="2026-02-01T10:00:00Z",
                        commits=page([dict(commit=dict(oid=pr["head"]["sha"],
                                                       statusCheckRollup=None))]),
                        potentialMergeCommit=None,
                        headRefName=pr["head"]["ref"], baseRefName=pr["base"]["ref"],
                        headRepository=dict(nameWithOwner=pr["head"]["repo"]["full_name"]),
                        baseRefOid=pr["base"]["sha"],
                        baseRef=dict(name=pr["base"]["ref"], target=dict(oid=self.tip)),
                        author=dict(id=pr["user"]["node_id"], login=pr["user"]["login"]))
            repo = dict(id=self.target["node_id"], nameWithOwner=self.project)
            if "query StackMember" in document:
                assert variables["number"] == pr["number"]
                assert "pullRequests(" not in document
                repo["pullRequest"] = dict(node, state=pr["state"].upper())
            else:
                repo["pullRequests"] = page([node])
            return dict(data=dict(viewer=dict(id=VIEWER["node_id"]), repository=repo))
        if "fragment Inventory" in document:
            self.inventory_query = document
            threads = self.graphql(THREADS, {})["data"]["repository"]["pullRequest"]
            pr = dict(number=1, headRefOid=self.pr["head"]["sha"],
                      headRefName=self.pr["head"]["ref"], baseRefName=self.pr["base"]["ref"],
                      comments=page([]), reviews=page([]), **threads)
            return dict(data=dict(repository=dict(pr1=pr)))
        if document == RESOLVE:
            self.resolved = True
            return dict(data=dict(resolveReviewThread=dict(thread=dict(id="t", isResolved=True))))
        if document == REPLIES:
            assert variables == dict(id="t", cursor="more")
            return dict(data=dict(node=dict(comments=page([dict(id="reply")]))))
        assert document == THREADS
        threads = []
        for row in self.comments:
            if "in_reply_to_id" in row:
                continue
            number = row["id"] - 10
            replied = any(c.get("in_reply_to_id") == row["id"] for c in self.comments)
            threads.append(dict(
                id=f"t{number}" if number else "t", isResolved=self.resolved,
                isOutdated=self.outdated,
                comments=page([dict(id=f"root{number}")], "more" if replied else None),
            ))
        return dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=page(threads)))))


class GitHubReadTest(unittest.TestCase):
    def setUp(self):
        self.api = GitHub(Path("."), "example/driver", inventory=True)
        self.delay = self.enterContext(patch("ori.mr.forge.reads.time.sleep"))
        self.read = self.enterContext(patch("ori.mr.forge.reads.subprocess.check_output"))

    def test_paginated_read_discards_partial_output_before_retry(self):
        error = subprocess.CalledProcessError(
            1, ["gh"], output=b'[[{"id":1}]]', stderr=b"Get private: dial tcp: i/o timeout",
        )
        self.read.side_effect = [error, b'[[{"id":2}],[{"id":3}]]']
        self.assertEqual(self.api.pages("pulls/1/comments"), [{"id": 2}, {"id": 3}])
        first, second = self.read.call_args_list
        self.assertEqual(first, second)
        self.assertIn("--paginate", first.args[0])
        self.delay.assert_called_once_with(1)

    def test_query_retries_once_and_omits_raw_errors(self):
        failed = subprocess.CalledProcessError(1, ["gh"], stderr=b"private HTTP 504")
        self.read.side_effect = [subprocess.TimeoutExpired("gh", 120), failed]
        with self.assertRaises(subprocess.SubprocessError) as failure:
            self.api.threads.query(THREADS, number=1)
        self.assertEqual(str(failure.exception),
                         "gh graphql after two attempts: HTTP 504 Gateway Timeout")
        first, second = self.read.call_args_list
        self.assertEqual(first, second)
        self.delay.assert_called_once_with(1)

    def test_permission_error_stops_immediately(self):
        self.read.side_effect = subprocess.CalledProcessError(1, ["gh"], stderr=b"HTTP 403")
        with self.assertRaisesRegex(subprocess.SubprocessError, "^gh pulls: HTTP 403 Forbidden$"):
            self.api.api("pulls?head=private")
        self.read.assert_called_once()
        self.delay.assert_not_called()

    def test_uncertain_writes_are_never_replayed(self):
        for path, method, payload in (("issues/1/comments", "POST", {"body": "note"}),
                                      ("issues/comments/20", "DELETE", {}),
                                      ("pulls/1", "PATCH", {"title": "title"}),
                                      ("graphql", "POST", {"query": RESOLVE})):
            timeout = subprocess.TimeoutExpired("gh", 120)
            with (self.subTest(path=path),
                  patch("ori.mr.forge.github.subprocess.run", side_effect=timeout) as run):
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.api.api(path, method=method, payload=payload)
                run.assert_called_once()
        self.read.assert_not_called()
        self.delay.assert_not_called()


class GitHubReviewTest(unittest.TestCase):
    def setUp(self):
        self.api = Fixture()
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.monitor = Review(self.api, self.db, MESSAGES)
        self.enterContext(patch("ori.mr.review.passes.changed_files",
                                return_value=[("old.c", "new.c")]))
        self.enterContext(patch("ori.mr.review.anchors.unique_line", return_value=1))

    def ready(self, *, repeat=False, model="model"):
        claim = self.monitor.start(1, self.version if repeat else None, again=repeat)
        self.token = claim["token"]
        self.version = claim["version"]["id"]
        plan = self.monitor.review_passes(1, self.token, scope="standard")
        for role in plan["required"]:
            self.monitor.review_passes(1, self.token, role=role, agent=role, models=[model],
                                       findings=[], coverage={"reviewed": ["new.c"]})
        self.at = self.monitor.show(1, self.token)["discussion_at"]

    def publish(self, payload=INLINE):
        return publication.deliver(self.monitor, 1, self.token, self.at, payload)

    def finish(self):
        snap = self.monitor.show(1, self.token)
        return self.monitor.complete(1, self.version, self.token, snap["threads_at"])

    @patch("ori.mr.forge.github.subprocess.run")
    def test_gh_posts_a_single_comment_to_the_configured_repository(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = '{"id":10}'
        client = object.__new__(GitHub)
        client.repo, client.prefix = Path("."), "repos/example/driver"
        client.threads = Mock()
        client.threads.list.return_value = [dict(notes=[dict(id=10)])]
        position = dict(path="file.c", head="tip", side="RIGHT", line=3)
        client.create_thread(1, dict(head="tip"), dict(body="Finding", position=position))
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--hostname", "github.com", "repos/example/driver/pulls/1/comments",
            "--method", "POST", "--input", "-",
        ])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]),
                         dict(commit_id="tip", body="Finding", path="file.c", side="RIGHT", line=3))

    def test_fork_and_synthetic_merge_are_pinned_separately(self):
        snap = self.monitor.show(1)
        self.assertEqual(snap["version"]["source_repository"], "github.com/contributor/driver")
        self.assertEqual(snap["ci"]["state"], "failed")
        self.assertEqual(snap["synthetic_ci"]["state"], "passed")
        self.assertFalse(snap["synthetic_ci"]["current"])
        self.assertEqual(snap["synthetic_ci"]["parents"], ["tip", "head"])
        self.api.tip = "advanced"
        current = self.monitor.show(1)
        self.assertEqual(current["version"], snap["version"])
        self.assertIn("error", current["synthetic_ci"])
        self.api.pr["head"]["repo"] = None
        self.assertEqual(self.monitor.start(1)["reason"], "diff_pending")

    def test_author_rejects_movement_during_the_discussion_read(self):
        def move(iid):
            self.api.pr["head"]["sha"] = "next"
            return []

        with patch.object(self.api, "discussions", side_effect=move):
            with self.assertRaisesRegex(ValueError, "changed during author snapshot"):
                self.api.author_snapshot(1)

    def test_english_drafts_use_the_shared_header_and_signature(self):
        draft = MESSAGES.format_finding(dict(FINDING, test=True, blocker=True))
        self.assertEqual(draft, (
            "**Blocker · High priority · Issue introduced by the series · "
            "Defect in the test itself · Likelihood not assessed**\n\n"
            "A stale read can escape.\n\n— LLM Codex"
        ))
        for bad in (dict(attribution="preexisting"), dict(likelihood="rare"),
                    dict(models=["not a model"]), dict(body="<!-- ori-mr-review:spoof -->")):
            with self.subTest(fields=bad), self.assertRaises(ValueError):
                MESSAGES.format_finding(dict(FINDING, **bad))

    def test_sdk_and_driver_share_the_header_but_filter_different_causes(self):
        sdk = review_messages(fixture("sdk"))
        issue = dict(FINDING, attribution="worsened", likelihood="low", models=["m", "m"])
        self.assertEqual(MESSAGES.format_finding(issue), sdk.format_finding(issue))
        earlier = dict(issue, attribution="preexisting")
        self.assertEqual(sdk.format_finding(earlier), (
            "**High priority · Pre-existing issue in touched code · Low likelihood**\n\n"
            "A stale read can escape.\n\n— LLM Codex · `m`"
        ))
        with self.assertRaisesRegex(ValueError, "introduced or worsened"):
            MESSAGES.format_finding(earlier)

    def test_sdk_rejects_unrelated_or_unattributed_public_findings(self):
        messages = review_messages(fixture("sdk"))
        for cause in ("unrelated", None):
            with self.subTest(cause=cause), self.assertRaisesRegex(ValueError, "attribution"):
                messages.format_finding(dict(FINDING, attribution=cause))

    def test_publication_refreshes_discussions_without_reloading_checks(self):
        self.ready()
        self.api.merge_bases.clear()
        with patch.object(self.api, "api", wraps=self.api.api) as calls:
            self.monitor.show(1, self.token)
            self.publish()
        paths = [call.args[0] for call in calls.call_args_list]
        self.assertEqual(sum("/compare/" in path for path in paths), 1)
        self.assertFalse(any("/check-runs" in path or "/actions/runs" in path for path in paths))
        self.assertEqual(sum("/issues/1/comments" in path for path in paths), 2)
        self.api.pr["head"]["sha"] = "changed"
        with self.assertRaisesRegex(ValueError, "version changed"):
            self.monitor.show(1, self.token)

    def test_publication_requires_completed_passes_and_a_verified_file(self):
        claim = self.monitor.start(1)
        with self.assertRaisesRegex(ValueError, "plan-passes"):
            publication.deliver(self.monitor, 1, claim["token"], claim["discussion_at"], INLINE)
        self.monitor.release(1, claim["token"])
        self.ready()
        for request in (
            dict(finding=FINDING),
            dict(INLINE, anchor=dict(path="absent.c", quote="new")),
            dict(INLINE, finding=dict(FINDING, models=["invented"])),
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.publish(request)
        self.assertFalse(self.api.writes)
        self.assertFalse(self.monitor.show(1, self.token)["pending_publications"])

    def test_each_finding_gets_its_own_receipt_and_no_summary(self):
        self.ready()
        first = self.publish()
        other = dict(finding=dict(FINDING, body="A second cause."),
                     anchor=dict(path="new.c", quote="new"))
        with self.assertRaisesRegex(ValueError, "refresh discussions"):
            self.publish(other)
        self.at = self.monitor.show(1, self.token)["discussion_at"]
        second = self.publish(other)
        self.assertEqual(self.publish(), first)
        self.assertEqual(self.publish(other), second)
        self.assertEqual((first["root_note"], second["root_note"]), (10, 11))
        done = self.finish()
        self.assertEqual(done["outstanding_agent_threads"], ["t", "t1"])
        self.assertIsNone(done["completion_note_id"])
        self.assertEqual([path for path, _ in self.api.writes],
                         ["pulls/1/comments"] * 2)
        for (_, payload), side in zip(self.api.writes[:2], ("LEFT", "RIGHT"), strict=True):
            self.assertEqual(payload["side"], side)
            self.assertTrue(payload["body"].startswith("**High priority · Issue introduced"))
            self.assertEqual(payload["body"].count("— LLM Codex · `model`"), 1)

    def test_status_appears_after_closure_and_updates_in_place(self):
        self.ready()
        self.publish()
        self.finish()
        self.assertEqual(self.api.issues, [])
        self.api.resolved = True
        follow = self.monitor.start(1)
        self.assertEqual(follow["action"], "follow_up")
        self.token = follow["token"]
        self.assertEqual(self.finish()["completion_note_id"], 20)
        self.ready(repeat=True, model="next")
        self.assertEqual(self.finish()["completion_note_id"], 20)
        self.assertEqual([path for path, _ in self.api.writes], [
            "pulls/1/comments", "issues/1/comments", "issues/comments/20",
        ])
        self.assertEqual(len(self.api.issues), 1)
        self.assertIn("— LLM Codex · `next`", self.api.issues[0]["body"])

    @patch("ori.mr.forge.github.subprocess.run")
    def test_gh_accepts_an_empty_delete_response(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = ""
        client = object.__new__(GitHub)
        client.repo, client.prefix = Path("."), "repos/example/driver"
        client.delete_note(1, 20)
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--hostname", "github.com", "repos/example/driver/issues/comments/20",
            "--method", "DELETE", "--input", "-",
        ])

    def test_another_discussion_moves_the_report_once(self):
        self.ready()
        self.assertEqual(self.finish()["completion_note_id"], 20)
        human = dict(id=80, node_id="human", user=OTHER, body="Discussion", html_url="issue")
        self.api.issues.append(human)
        for _ in range(2):
            self.ready(repeat=True)
            self.assertEqual(self.finish()["completion_note_id"], 21)
        self.assertEqual(self.api.issues[0], human)
        self.assertEqual([row["id"] for row in self.api.issues], [80, 21])
        self.assertEqual([path for path, _ in self.api.writes], [
            "issues/1/comments", "issues/1/comments", "issues/comments/20",
        ])

    def test_clean_status_recovers_after_lost_response(self):
        self.ready()
        self.api.lose_response = True
        with self.assertRaises(TimeoutError):
            self.finish()
        self.monitor.release(1, self.token)
        self.token = self.monitor.start(1)["token"]
        self.assertEqual(self.finish()["completion_note_id"], 20)
        self.assertEqual(len(self.api.writes), 1)

    def test_truncated_diff_and_incomplete_thread_inventory_fail_closed(self):
        self.ready()
        self.api.pr["changed_files"] = 2
        with self.assertRaisesRegex(ValueError, "incomplete GitHub file list"):
            self.publish()
        self.assertFalse(self.api.writes)
        self.api.pr["changed_files"] = 1
        self.publish()
        self.api.comments[0]["node_id"] = "unmatched"
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            self.monitor.show(1)

    def test_lost_comment_response_recovers_the_thread_then_reviews_the_next_push(self):
        self.ready()
        self.api.lose_response = True
        with self.assertRaises(TimeoutError):
            self.publish()
        self.monitor.release(1, self.token)
        self.monitor = Review(self.api, self.db, MESSAGES)
        self.token = self.monitor.start(1)["token"]
        receipt = self.publish()
        self.assertEqual(receipt["discussion"], "t")
        self.api.lose_response = False
        result = self.finish()
        self.assertIsNone(result["completion_note_id"])
        self.assertEqual(result["outstanding_agent_threads"], ["t"])
        [(path, comment)] = self.api.writes
        self.assertEqual((path, comment["commit_id"]), ("pulls/1/comments", "head"))
        self.assertEqual((comment["path"], comment["side"], comment["line"]), ("new.c", "LEFT", 1))
        self.assertIn("— LLM Codex · `model`", comment["body"])
        self.assertEqual(self.monitor.show(1)["reason"], "reviewed")
        self.api.pr["head"]["sha"] = "next"
        self.assertEqual(self.monitor.start(1)["action"], "incremental_review")

    def test_clean_review_posts_one_compact_status(self):
        self.ready()
        self.assertEqual(self.finish()["completion_note_id"], 20)
        [(path, payload)] = self.api.writes
        self.assertEqual(path, "issues/1/comments")
        self.assertIn("| Revision | `head` · base <code>master</code> (`base`) |", payload["body"])
        self.assertNotIn(self.version, payload["body"])
        self.assertIn("| First pass | ✅ Code · ✅ Tests |", payload["body"])
        self.assertIn("| Series | ✅ Series reviewed |", payload["body"])
        self.assertIn("| Outcome | No findings |", payload["body"])
        self.assertEqual(self.monitor.show(1)["reason"], "reviewed")

    def test_unmatched_quote_opens_a_file_thread(self):
        self.ready()
        with patch("ori.mr.review.anchors.unique_line", return_value=None):
            receipt = self.publish()
        self.assertEqual(receipt["discussion"], "t")
        [(path, payload)] = self.api.writes
        self.assertEqual(path, "pulls/1/comments")
        self.assertEqual((payload["path"], payload["subject_type"]), ("new.c", "file"))
        self.assertNotIn("line", payload)
        self.assertNotIn("side", payload)
        self.assertIn("Location — <code>old.c</code>", payload["body"])
        self.assertIsNone(self.finish()["completion_note_id"])
        self.assertEqual(self.api.issues, [])

    def test_missing_clean_status_schedules_follow_up(self):
        self.ready()
        self.finish()
        self.api.issues.clear()
        self.assertEqual(self.monitor.show(1)["reason"], "completion_pending")
        self.assertEqual(self.monitor.start(1)["action"], "follow_up")
        self.assertEqual(len(self.api.writes), 1)

    def test_wrong_anchor_cannot_register_a_thread(self):
        self.ready()
        self.api.lose_response = True
        with self.assertRaises(TimeoutError):
            self.publish()
        self.api.comments[0]["original_line"] = 2
        with self.assertRaisesRegex(ValueError, "different position"):
            self.monitor.show(1, self.token)
        self.assertFalse(self.db.execute("SELECT * FROM agent_threads").fetchall())

    def test_author_objection_requires_an_independent_reviewer_decision(self):
        self.api.pr["user"] = VIEWER
        self.ready()
        self.publish()
        self.finish()
        author = Author(self.api, self.db)
        thread = author.inspect(1)["threads"][0]
        body = MESSAGES.format_reply("The caller holds the lock.")
        response = author.respond(1, "t", thread["snapshot"], body, "driver")
        self.assertEqual(response, dict(iid=1, thread="t", reply=11, resolved=False))
        self.assertFalse(self.api.resolved)

        follow = self.monitor.start(1)
        self.assertEqual(follow["action"], "follow_up")
        self.assertEqual(follow["ready_roles"], ["threads"])
        self.assertEqual(follow["review_plan"]["passes"]["thread_ids"], ["t"])
        token = follow["token"]
        seen = follow["discussions"][0]["seen_at"]
        with self.assertRaisesRegex(ValueError, "current fixed"):
            self.monitor.update_thread(1, token, "t")
        verdict = dict(status="withdrawn", evidence="Verified the caller lock.", remaining=None)
        for changes in (dict(evidence=""), dict(remaining="Other caller")):
            with self.assertRaises(ValueError):
                self.monitor.update_thread(1, token, "t", seen_at=seen,
                                           verdict={**verdict, **changes})
        self.monitor.review_passes(1, token, role="threads", agent="reviewer", findings=[],
                                   thread_verdicts={"t": dict(verdict, seen_at=seen)})
        self.assertEqual(self.monitor.show(1, token)["pending_resolutions"], ["t"])
        self.monitor.update_thread(1, token, "t")
        self.assertTrue(self.api.resolved)

    def test_outdated_is_open_and_reply_and_resolution_are_separate(self):
        self.ready()
        self.publish()
        self.finish()
        self.api.outdated = True
        follow = self.monitor.start(1)
        self.assertEqual(follow["action"], "follow_up")
        thread = follow["discussions"][0]
        self.assertEqual(thread["status"], "open")
        self.assertTrue(thread["outdated"])
        token = follow["token"]
        with self.assertRaisesRegex(ValueError, "fixed or withdrawn verdict"):
            self.monitor.update_thread(1, token, "t")
        self.monitor.update_thread(1, token, "t", "Please clarify.", seen_at=thread["seen_at"])
        current = self.monitor.show(1, token)["discussions"][0]
        self.assertEqual([n["id"] for n in current["notes"]], [10, 11])
        self.assertEqual(current["notes"][1]["body"].rsplit("\n\n", 1)[0],
                         "Please clarify.\n\n— LLM Codex")
        self.assertFalse(self.api.resolved)
        self.monitor.update_thread(1, token, "t", seen_at=current["seen_at"], verdict=dict(
            status="fixed", evidence="guard at head", remaining=None))
        self.monitor.update_thread(1, token, "t")
        self.assertTrue(self.api.resolved)

    def test_stale_discussion_or_revision_blocks_submission(self):
        self.ready()
        human = dict(id=40, node_id="human", user=OTHER, body="Update", html_url="issue")
        self.api.issues.append(human)
        with self.assertRaisesRegex(ValueError, "refresh discussions"):
            self.publish()
        self.api.pr["head"]["sha"] = "new"
        with self.assertRaisesRegex(ValueError, "version changed"):
            self.publish()
        self.assertFalse(self.api.writes)

    def test_unknown_delivery_blocks_resubmission(self):
        self.ready()
        with patch.object(self.api, "create_thread", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.publish()
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.publish()
        self.assertFalse(self.api.writes)
        pending, = self.monitor.show(1, self.token)["pending_publications"]
        publication.discard(self.monitor, 1, self.token, pending["marker"])
        self.publish()
        self.assertEqual(len(self.api.writes), 1)
