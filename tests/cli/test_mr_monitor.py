"""Exercise review decisions, version selection and discussion receipts offline."""

import copy
import fcntl
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import ori.mr.review.passes as mr_passes
from ori.common.git import CheckError
from ori.journal import database, stats
from ori.mr.forge.gitlab import GitLab, discussion_item, note_item
from ori.mr.forge.origin import project_from_origin
from ori.mr.inventory import fetch
from ori.mr.monitor import Monitor
from ori.mr.review import publication, tasks
from ori.mr.review.messages import Messages
from ori.mr.review.session import CLAIM_SECONDS, Review
from ori.mr.state import digest
from ori.mr.status import View, fill
from ori.mr.threads import save_verdict
from ori.project.registry import LocalProject
from tests.cli.mr_database import assess, journal, submit, transport
from tests.fixture_projects import fixture

MESSAGES = Messages("ru")


def ori_monitor(api, db):
    return Review(api, db, MESSAGES)


def queue_view(review):
    group = dict(errors=[])
    entry = LocalProject(Path.cwd(), review="all")
    fill(group, review.state, fetch(review.api, "app", everyone=True), entry, fixture("app"),
         View(reviews=True, iid=1), {})
    return group["merge_requests"][0]["review"]


def version(number, base="a", head="b", *, target="develop"):
    return dict(id=number, base=base, head=head,
                source_repository="gitlab/host/10", target_repository="gitlab/host/10",
                source_branch="topic", target_branch=target)


def gitlab_version(number, base="a", head="b"):
    return {"id": number, "base_commit_sha": base, "start_commit_sha": "s", "head_commit_sha": head}


def note(n, author, **fields):
    return {"id": n, "author": {"id": author}, "body": "comment", **fields}


class FakeGitLab(GitLab):
    repo = Path.cwd()
    scope = "gitlab/host/10/1"
    mrs = "/projects/10/merge_requests"
    user_id = 1
    project = "team/app"

    def __init__(self):
        self.items = {}
        self.last_note = 99

    def next_id(self, discussions):
        self.last_note = max(self.last_note + 1, 100 + len(discussions))
        return self.last_note

    def add(self, iid, *, target_branch="develop", **changes):
        item = dict(
            iid=iid, title="MR", web_url=f"mr/{iid}",
            author={"id": 2},
            state="open",
            draft=False,
            version=version(20, target=target_branch),
            ci=None,
            discussions=[],
        )
        item.update(changes)
        self.items[iid] = item
        return item

    def batch(self, rows, submit, bases):
        for row in rows:
            iid = row["iid"]
            yield row, submit(self.pin_revision, iid), submit(self.discussions, iid)

    def approved(self, item):
        return False

    def list_open(self):
        return [r for r in self.items.values() if r["state"] == "open"]

    def discussion(self, iid, discussion_id):
        return next(d for d in self.items[iid]["discussions"] if d["id"] == discussion_id)

    def discussions(self, iid):
        discussions = copy.deepcopy(self.items[iid]["discussions"])
        for thread in discussions:
            thread["notes"] = [note_item(n) for n in thread["notes"]]
        return discussions

    def post_note(self, iid, body):
        discussions = self.items[iid]["discussions"]
        row = note(self.next_id(discussions), self.user_id, body=body)
        discussions.append({"id": f"note-{row['id']}", "status": "comment", "notes": [row]})
        return row

    def post(self, path, payload, *, method="POST"):
        if method == "DELETE" and "/notes/" in path:
            _, iid, _, nid = path.rsplit("/", 3)
            thread = self.discussion(int(iid), f"note-{nid}")
            assert len(thread["notes"]) == 1 and thread["status"] == "comment"
            self.items[int(iid)]["discussions"].remove(thread)
            return
        if method == "PUT" and "/notes/" in path:
            _, iid, _, nid = path.rsplit("/", 3)
            row = self.discussion(int(iid), f"note-{nid}")["notes"][0]
            row.update(payload)
            return row.copy()
        if method == "PUT":
            _, iid, _, tid = path.rsplit("/", 3)
            thread = self.discussion(int(iid), tid)
            thread["status"] = "resolved"
            thread["notes"][0].update(resolvable=True, resolved=True)
            return copy.deepcopy(thread)
        if path.endswith("/notes"):
            _, iid, _, tid, _ = path.rsplit("/", 4)
            notes = self.discussion(int(iid), tid)["notes"]
            reply = note(1000 + len(notes), self.user_id, **payload)
            notes.append(reply)
            return reply
        iid = int(path.split("/")[-2])
        discussions = self.items[iid]["discussions"]
        root = note(self.next_id(discussions), self.user_id, resolvable=True, resolved=False,
                    **payload)
        discussion = {"id": f"d-{root['id']}", "status": "open", "notes": [root]}
        discussions.append(discussion)
        return discussion

    def discussion_snapshot(self, iid):
        return self.review_snapshot(iid)

    def review_snapshot(self, iid, *, pin=None):
        return dict(pin or self.pin_revision(iid), discussions=self.discussions(iid))

    def pin_revision(self, iid):
        item = copy.deepcopy(self.items[iid])
        if v := item["version"]:
            item["diff"] = dict(id=v["id"], start="s", base=v["base"], head=v["head"])
            item["order"] = v["id"]
        del item["discussions"]
        return item


def register_thread(monitor, iid, tid, root):
    """Seed an already published thread. Live ownership comes only from confirmed delivery."""
    with monitor.db:
        monitor.db.execute("INSERT INTO agent_threads VALUES (?, ?, ?, ?)",
                           (monitor.scope, iid, tid, root))


def review_thread(monitor, token, tid, evidence, remaining, status="unchanged"):
    snap = monitor.show(1, token)
    thread = next(d for d in snap["discussions"] if d["id"] == tid)
    verdict = dict(status=status, evidence=evidence, remaining=remaining, seen_at=thread["seen_at"])
    submit(monitor, 1, token, role="threads", agent="independent", findings=[],
                          thread_verdicts={tid: verdict})


def reconcile_threads(monitor, token):
    snap = monitor.show(1, token)
    for d in snap["discussions"]:
        if d["id"] in snap["recheck_threads"]:
            monitor.update_thread(1, token, d["id"], seen_at=d["seen_at"], verdict=dict(
                status="unchanged", evidence="same pinned code", remaining="original trigger"))


def publish(monitor, token, payload):
    inspected = monitor.show(1, token)["discussion_at"]
    return transport(monitor, 1, token, inspected, payload)


def submit_passes(monitor, token, *, reconcile=True, models=None, scope="standard"):
    snapshot = monitor.show(1, token)
    if snapshot["review_plan"]["action"] == "follow_up":
        passes = snapshot["review_plan"].get("passes")
        if not passes:
            reconcile_threads(monitor, token)
            return
    else:
        passes = monitor.review_passes(1, token, scope=scope)
    snapshots = {d["id"]: d.get("seen_at") for d in monitor.show(1, token)["discussions"]}
    for role in passes["required"]:
        coverage = {"reviewed": passes.get("assigned_paths", {}).get(role, [])}
        submit(
            monitor, 1, token, role=role, agent=role, findings=[], models=models,
            coverage=coverage if role != "threads" else None,
            thread_verdicts={tid: dict(seen_at=snapshots[tid], status="unchanged",
                                       evidence="same pinned code",
                                       remaining="original trigger")
                             for tid in passes["thread_ids"]} if role == "threads" else None,
        )
    if reconcile and "threads" not in passes["required"]:
        reconcile_threads(monitor, token)


class ReviewNoteTest(unittest.TestCase):
    def test_english_notice_uses_the_reply_signature_and_no_operator_instructions(self):
        self.assertEqual(Messages("en").verification_notice(model="writer-v2"), (
            "I couldn't verify this finding automatically. I'm leaving the discussion open."
            "\n\n— LLM Codex · `writer-v2`"
        ))

    def test_kernel_retry_and_completion_keep_one_table_and_verified_models(self):
        pinned = version(21, head="a5032815f2c8", base="e97110d83b6a")
        files = ["a.c", "b.c", "c.c", "test.c"]
        passes = dict(
            paths=files, required=["code", "tests", "kernel"],
            interruptions={"kernel": 1},
            results={
                "code": dict(coverage={"reviewed": files[:3]}, models=["model-v1"]),
                "tests": dict(coverage={"reviewed": files[3:]}, models=["model-v1"]),
            },
        )

        def render(pending):
            return MESSAGES.review_note(pinned, None, passes=passes,
                                        published={"a", "b", "c"},
                                        threads=dict(a="one", b="two", c="three"),
                                        pending=dict.fromkeys(pending, "retry"),
                                        automatic=True).splitlines()

        expected = [
            "| Основное ревью | 🟡 Продолжается |",
            "|---|---|",
            "| Ревизия | `a5032815f` · база <code>develop</code> (`e97110d83`) |",
            "| Файлы | ✅ Code · ✅ Tests · ❌ Kernel |",
            "| Замечания | Открыто 3 · [1](one) [2](two) [3](three) |",
            "| Далее | 🔄 Автоповтор · Kernel |",
            "",
            "— LLM Codex · `model-v1`",
        ]
        self.assertEqual(render(["kernel"]), expected)
        passes["results"]["kernel"] = dict(
            coverage=dict(reviewed=files[1:3], skipped={files[0]: "missing"}), models=["model-v2"]
        )
        expected[0] = "| Основное ревью | 🟠 Завершено частично |"
        expected[3] = "| Файлы | ✅ Code · ✅ Tests · ⚠️ Kernel (пропущены файлы) |"
        del expected[5]
        expected[-1] += " · `model-v2`"
        self.assertEqual(render([]), expected)

    def test_follow_up_only_reports_assigned_checks_and_current_verdicts(self):
        passes = dict(
            paths=["file.c"], required=["threads", "code"], thread_ids=["a", "b", "c", "d"],
            interruptions={"code": 6}, rechecked={"b": "fixed"},
            results={"threads": dict(thread_verdicts={
                "a": dict(status="fixed"), "b": dict(status="unchanged"),
                "c": dict(status="withdrawn"), "d": dict(status="partial"),
            }, models=["model-v3"])},
        )
        note = MESSAGES.review_note(version(21), "old", passes=passes, published=set(),
                                    threads=dict(a=None, b=None, c=None, d="open"))
        self.assertEqual(note.splitlines(), [
            "| Повторное ревью | 🟠 Завершено частично |",
            "|---|---|",
            "| Ревизия | `old` → `b` · база <code>develop</code> (`a`) |",
            "| Файлы | ❌ Code |",
            "| Threads | ✅ Проверено 1 · Закрыто 3 |",
            "| Замечания | [Открыто 1](open) |",
            "",
            "— LLM Codex · `model-v3`",
        ])

    def test_thread_attempts_and_missing_reports_in_english(self):
        passes = dict(paths=["a.c", "b.c"], required=["threads", "code"], thread_ids=["a", "b"],
                      results={}, interruptions={"threads": 2, "code": 1})
        messages = Messages("en")

        def render(pending):
            return messages.review_note(version(21), "old", passes=passes, published={"c"},
                                        threads=dict(a="one", b="two", c="three"),
                                        pending=dict.fromkeys(pending, "retry"),
                                        automatic=True)

        progress = render(["threads", "code"])
        self.assertIn("| Threads | ⚠️ 0/2 verified |", progress)
        self.assertIn("| Next | 🔄 Automatic retry · Threads, Code |", progress)
        passes["interruptions"].update(threads=3, code=6)
        final = render([])
        self.assertIn("| Follow-up review | 🟠 Partially completed |", final)
        self.assertIn("| Threads | ⚠️ 0/2 verified |", final)
        self.assertIn("| Files | ❌ Code |", final)
        self.assertNotIn("| Next |", final)
        self.assertNotIn("Interruptions", final)
        self.assertTrue(final.endswith("— LLM Codex"))

    def test_clean_and_skipped_checks_use_distinct_outcomes(self):
        code = dict(coverage=dict(reviewed=["a", "b"]), models=["model-v1"])
        threads = dict(thread_verdicts={"old": dict(status="fixed")})
        passes = dict(required=["threads", "code"], paths=["a", "b"],
                      thread_ids=["old"], results=dict(threads=threads, code=code))

        def render():
            return MESSAGES.review_note(version(21), "old", passes=passes, published=set(),
                                        threads={"old": None})

        note = render()
        self.assertEqual(mr_passes.completeness(passes), "complete")
        self.assertIn("✅ Все прежние треды ревьюера закрыты", note)
        self.assertIn("Замечаний нет", note)
        self.assertNotIn("| Замечания |", note)
        self.assertNotIn("файл", note)
        self.assertTrue(note.endswith("— LLM Codex · `model-v1`"))
        code["coverage"] = dict(reviewed=["a"], skipped={"b": "private reason"})
        note = render()
        self.assertEqual(mr_passes.completeness(passes), "partial")
        self.assertIn("🟠 Завершено частично", note)
        self.assertIn("⚠️ Code (пропущены файлы)", note)
        self.assertNotIn("| Далее |", note)
        self.assertNotIn("private reason", note)
        self.assertNotIn("Замечаний нет", note)

    def test_unverified_threads_use_the_latest_verdict_and_link_the_open_root(self):
        passes = dict(required=["threads", "threads2"], paths=[], thread_ids=["a"], results={
            "threads": dict(thread_verdicts={"a": dict(status="unverified")}),
            "threads2": dict(thread_verdicts={"a": dict(status="unverified")}),
        })
        note = Messages("en").review_note(version(21), "old", passes=passes, published=set(),
                                          threads={"a": "root"})
        self.assertIn("| Threads | ⚠️ 1 unverified |", note)
        self.assertIn("| Threads2 | ⚠️ 1 unverified |", note)
        self.assertIn("| Findings | [1 open](root) |", note)
        self.assertNotIn("| Next |", note)
        passes["rechecked"] = {"a": "unchanged"}
        self.assertEqual(mr_passes.completeness(passes), "complete")

    def test_follow_up_replaces_all_thread_slots_and_preserves_untouched_verdicts(self):
        for tid in ("a", "b"):
            old = dict(thread_verdicts={"a": dict(status="unchanged", seen_at="old")})
            previous = dict(required=["threads", "threads2"], paths=[], thread_ids=["a"],
                            results={"threads": old, "threads2": old})
            new = dict(thread_verdicts={tid: dict(status="unchanged", seen_at="new")})
            current = dict(required=["threads"], thread_ids=[tid], results={"threads": new})
            merged = mr_passes.follow_up(previous, current)
            self.assertEqual(merged["required"], ["threads"])
            self.assertEqual(merged["results"], current["results"])
            self.assertEqual(mr_passes.completeness(merged), "complete")

    def test_code_leaves_counts_to_findings_and_lists_each_open_thread_once(self):
        passes = dict(required=["threads", "code"], paths=["a"],
                      thread_ids=["old"], results={
            "threads": dict(thread_verdicts={"old": dict(status="unchanged")}),
            "code": dict(coverage=dict(reviewed=["a"])),
        }, decisions={
            "code-1": dict(status="published", discussion="d"),
            "code-2": dict(status="duplicate", discussion="old"),
            "code-3": dict(status="published", discussion="missing"),
            "v1-code-1": dict(status="published", discussion="carried"),
        })
        note = Messages("en").review_note(
            version(21), "old", passes=passes, published={"d", "carried"},
            threads=dict(old="old-root", d="code-root", carried="previous-root"),
        )
        self.assertIsNone(note)
        passes["results"].pop("threads")
        note = Messages("en").review_note(
            version(21), "old", passes=passes, published={"d", "carried"},
            threads=dict(old="old-root", d="code-root", carried="previous-root"),
            pending={"threads": "running"},
        )
        self.assertIn("🟡 In progress", note)
        self.assertIn("| Files | ✅ Code |", note)
        self.assertIn("| Findings | 2 published this revision · 3 open · ", note)
        for url in ("old-root", "code-root", "previous-root"):
            self.assertEqual(note.count(f"]({url})"), 1)
        self.assertEqual(note.count("[1]"), 1)
        self.assertIn("| Next | Awaiting result · Threads |", note)

    def test_partial_report_requires_explicit_closure_for_a_published_thread(self):
        def render(threads):
            return Messages("en").review_note(
                version(21), "old", passes=dict(required=["code"], paths=["a"], results={}),
                published={"new"}, threads=threads, pending={"code": "awaiting"},
            )

        self.assertIn("1 published this revision · 1 unavailable", render({}))
        self.assertNotIn("All closed", render({}))
        self.assertIn("1 published this revision · All closed", render({"new": None}))

    def test_closed_thread_retires_missing_verification(self):
        passes = dict(required=["threads"], paths=[], thread_ids=["t"], results={
            "threads": dict(thread_verdicts={"t": dict(status="unverified")}),
        })
        note = Messages("en").review_note(version(21), "old", passes=passes,
                                          published=set(), threads={"t": None})
        self.assertIn("🟢 Completed", note)
        self.assertIn("✅ All previous reviewer threads closed", note)
        self.assertNotIn("unverified", note)

    def test_wait_for_sibling_before_announcing_a_retry(self):
        passes = dict(required=["threads", "code"], paths=["a"], thread_ids=["t"],
                      results={}, interruptions=dict(code=1))
        self.assertIsNone(Messages("en").review_note(
            version(21), "old", passes=passes, published=set(), threads={"t": "root"},
            pending=dict(threads="running", code="retry"), automatic=True,
        ))
        note = Messages("en").review_note(
            version(21), "old", passes=passes, published={"t"}, threads={"t": "root"},
            pending=dict(threads="running", code="retry"), automatic=True,
        )
        self.assertIn("| Files | ❌ Code |", note)
        self.assertIn("| Threads | 🔵 Running |", note)
        self.assertIn("| Next | Awaiting result · Threads |", note)
        self.assertNotIn("🔄", note)

    def test_empty_diff_with_markdown_in_target_keeps_two_columns(self):
        pinned = version(21, target="topic|a`b")
        passes = dict(paths=[], required=[], results={})
        note = MESSAGES.review_note(pinned, None, passes=passes, published=set(), threads={})
        self.assertIn("| Итог | Изменений для проверки нет |", note)
        repeat = MESSAGES.review_note(pinned, "old", passes=passes, published=set(), threads={})
        self.assertIn("Изменений с предыдущей ревизии нет", repeat)
        self.assertIn("<code>topic&#124;a&#96;b</code>", note)
        self.assertEqual([line.count("|") for line in note.splitlines() if line], [3, 3, 3, 3, 0])


class InventoryTest(unittest.TestCase):
    @property
    def queue(self):
        return Monitor(self.monitor)

    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.enterContext(patch("ori.mr.review.passes.changed_files", return_value=[
            ("replica.c", "replica.c"), ("notes.md", "notes.md"),
        ]))
        self.db = self.enterContext(journal())
        self.api = FakeGitLab()
        self.monitor = ori_monitor(self.api, self.db)

    def test_thread_receipts_require_each_assigned_verdict(self):
        plan = {"required": ["threads"], "results": {}, "thread_ids": ["one"], "paths": []}
        row = dict(status="fixed", evidence="new guard in replica.c", remaining=None, seen_at="s1")
        for verdicts in ({}, {"other": row}, {"one": {**row, "evidence": ""}}):
            with self.assertRaises(ValueError):
                mr_passes.record(plan, "threads", "a", findings=[], thread_verdicts=verdicts)
        mr_passes.record(plan, "threads", "a", findings=[], thread_verdicts={"one": row})
        self.assertEqual(plan["results"]["threads"]["thread_verdicts"], {"one": row})

    def test_thread_receipt_needs_seen_at(self):
        plan = {"required": ["threads"], "results": {}, "thread_ids": ["one"], "paths": []}
        for status in ("fixed", "withdrawn", "partial", "unchanged"):
            verdict = dict(status=status, evidence="pinned code",
                           remaining=None if status in mr_passes.RESOLVABLE else "trigger")
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "seen_at"):
                mr_passes.record(
                    plan, "threads", "a", findings=[], thread_verdicts={"one": verdict}
                )
            self.assertFalse(plan["results"])

    def test_resolve_requires_current_fixed_decision(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        mr = self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        mr["version"] = version(21, head="amended")
        token = self.monitor.claim(1, 21)["token"]
        submit_passes(self.monitor, token)  # The threads reviewer returned unchanged.
        self.api.post = Mock(wraps=self.api.post)
        update = self.monitor.update_thread

        def inspect():
            return self.monitor.show(1, token)["discussions"][0]["seen_at"]

        fixed = dict(status="fixed", evidence="new guard in replica.c", remaining=None)
        at = inspect()
        with self.assertRaisesRegex(ValueError, "current fixed"):
            update(1, token, "ours")
        for status in ("partial", "unverified"):
            update(1, token, "ours", verdict={**fixed, "status": status, "remaining": "case X"},
                   seen_at=at)
            with self.assertRaisesRegex(ValueError, "current fixed"):
                update(1, token, "ours")
        update(1, token, "ours", verdict=fixed, seen_at=at)
        ours["notes"].append(note(2, 2, body="What about case X?"))
        with self.assertRaisesRegex(ValueError, "current fixed"):
            update(1, token, "ours")
        with self.assertRaisesRegex(ValueError, "discussion changed"):
            update(1, token, "ours", verdict=fixed, seen_at=at)
        update(1, token, "ours", verdict=fixed, seen_at=inspect())
        ours["status"] = "resolved"
        inspect()
        ours["status"] = "open"
        with self.assertRaisesRegex(ValueError, "current fixed"):
            update(1, token, "ours")
        self.api.post.assert_not_called()
        update(1, token, "ours", verdict=fixed, seen_at=inspect())
        self.assertEqual(update(1, token, "ours"), {"resolved": "ours"})
        self.api.post.assert_called_once_with(f"{self.api.mrs}/1/discussions/ours",
                                              {"resolved": True}, method="PUT")

    def test_rejected_operation_keeps_observed_closure_or_disappearance(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        mr = self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        self.api.post = Mock(wraps=self.api.post)
        for operation in ("resolve", "complete", "missing"):
            with self.subTest(operation=operation):
                snap = self.monitor.show(1, token)
                seen = snap["discussions"][0]["seen_at"]
                fixed = dict(status="fixed", evidence="guard added", remaining=None)
                self.monitor.update_thread(1, token, "ours", verdict=fixed, seen_at=seen)
                if operation == "missing":
                    mr["discussions"] = []
                else:
                    ours["status"] = "resolved"
                with self.assertRaisesRegex(ValueError, "registered agent thread|threads changed"):
                    if operation == "complete":
                        self.monitor.complete(1, 20, token, snap["threads_at"])
                    else:
                        self.monitor.update_thread(1, token, "ours")
                ours["status"] = "open"
                mr["discussions"] = [ours]
                with self.assertRaisesRegex(ValueError, "current fixed"):
                    self.monitor.update_thread(1, token, "ours")
                after = self.monitor.show(1, token)
                self.assertNotEqual(seen, after["discussions"][0]["seen_at"])
                self.assertEqual(after["recheck_threads"], ["ours"])
        self.api.post.assert_not_called()

    def test_claimed_snapshots_invalidate_fixed_after_transient_reply(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        fixed = dict(status="fixed", evidence="guard added", remaining=None)
        for action in ("decide", "discard", "publish", "promote", "plan", "show"):
            with self.subTest(action=action):
                seen = self.monitor.show(1, token)["discussions"][0]["seen_at"]
                self.monitor.update_thread(1, token, "ours", verdict=fixed, seen_at=seen)
                ours["notes"].append(note(2, 2))
                if action == "decide":
                    with self.assertRaises(ValueError):
                        self.monitor.decide(1, token, {"unknown": {}})
                elif action == "discard":
                    with self.assertRaisesRegex(ValueError, "no unpublished"):
                        publication.discard(self.monitor, 1, token, "unknown")
                elif action == "publish":
                    with self.assertRaisesRegex(ValueError, "refresh discussions"):
                        transport(self.monitor, 1, token, "stale", {
                            "finding": {"priority": "low", "body": "Other issue"},
                        })
                elif action == "promote":
                    self.monitor.promote_full(1, token)
                elif action == "show":
                    self.monitor.show(1)
                else:
                    self.monitor.review_passes(1, token, scope="standard")
                ours["notes"].pop()
                with self.assertRaisesRegex(ValueError, "current fixed"):
                    self.monitor.update_thread(1, token, "ours")

    def test_threads_pass_binds_verdict_to_assigned_snapshot(self):
        threads = [{"id": name, "status": "open", "notes": [note(i, 1)]}
                   for i, name in enumerate(("same", "changed"), 1)]
        mr = self.api.add(1, discussions=threads)
        for thread in threads:
            register_thread(self.monitor, 1, thread["id"], thread["notes"][0]["id"])
        self.finish()
        mr["version"] = version(21, head="new")
        token = self.monitor.claim(1, 21)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        inspected = self.monitor.show(1, token)["discussions"]
        threads[1]["notes"][0]["body"] = "edited while reviewer was working"
        fixed = dict(status="fixed", evidence="guard in new version", remaining=None)
        verdicts = {d["id"]: {**fixed, "seen_at": d["seen_at"]} for d in inspected
                    if d["agent_created"]}
        submit(self.monitor, 1, token, role="threads", agent="reviewer",
               findings=[], thread_verdicts=verdicts)
        self.api.post = Mock(wraps=self.api.post)
        with self.assertRaisesRegex(ValueError, "current fixed"):
            self.monitor.update_thread(1, token, "changed")
        self.monitor.update_thread(1, token, "same")
        mr["version"] = version(22, head="newer")
        with self.assertRaisesRegex(ValueError, "version changed"):
            self.monitor.update_thread(1, token, "same")

    def test_assigned_thread_missing_before_inspection_has_no_snapshot(self):
        thread = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        mr = self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        mr["version"] = version(21, head="amended")
        token = self.monitor.claim(1, 21)["token"]
        assignment = self.monitor.review_passes(1, token, scope="standard")
        self.assertEqual(assignment["thread_ids"], ["ours"])
        mr["discussions"].clear()
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["missing_agent_threads"], ["ours"])
        self.assertFalse(snap["discussions"])
        seen = self.monitor.state.current_claim(1)[1]["passes"]["thread_seen"]["ours"]
        verdicts = {"ours": dict(status="unverified", seen_at=seen, evidence="missing evidence",
                                 remaining="cannot inspect the reported trigger")}
        report = submit(self.monitor, 1, token, role="threads", agent="reviewer",
                        findings=[], thread_verdicts=verdicts)
        self.assertNotIn("results", report)
        saved = self.monitor.show(1, token)["review_plan"]["passes"]
        self.assertEqual(saved["results"]["threads"]["thread_verdicts"], verdicts)
        mr["discussions"].append(thread)
        self.assertEqual(self.monitor.show(1, token)["recheck_threads"], ["ours"])

    def test_reopened_after_assignment_is_rechecked_without_replaying_passes(self):
        old = {"id": "old", "status": "resolved", "notes": [note(1, 1)]}
        mr = self.api.add(1, discussions=[old])
        register_thread(self.monitor, 1, "old", 1)
        self.finish()
        mr["version"] = version(21, head="amended")
        token = self.monitor.claim(1, 21)["token"]
        submit_passes(self.monitor, token)
        old["status"] = "open"
        old["notes"].append(note(2, 2, body="This still happens"))
        with self.assertRaisesRegex(ValueError, "recheck outstanding"):
            publish(self.monitor, token, {"finding": {"priority": "low", "body": "New cause"}})
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 21)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], ["old"])
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            self.monitor.complete(1, 21, token, snap["threads_at"])
        self.assertEqual(set(snap["review_plan"]["passes"]["results"]), {"code", "tests"})
        review_thread(self.monitor, token, "old", "trace at amended", "trigger still reachable")
        self.monitor.complete(1, 21, token, snap["threads_at"])
        self.assertFalse(self.summary()["review_needed"])

    def test_older_publication_reconciled_after_incremental_assignment_needs_verdict(self):
        self.check_delayed_publication(waive_threads=False)

    def test_older_publication_reconciled_after_waiving_threads_needs_verdict(self):
        self.check_delayed_publication(waive_threads=True)

    def delayed_publication(self):
        item = self.api.add(1)
        self.finish()
        item["version"] = version(21, head="intermediate")
        first = self.monitor.claim(1, 21)["token"]
        submit_passes(self.monitor, first)
        with patch.object(self.monitor.findings, "confirm", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publish(self.monitor, first, {
                    "finding": {"priority": "high", "body": "Finding on intermediate head"}})
        delayed = item["discussions"].pop()
        self.monitor.release(1, first)
        item["version"] = version(22, head="latest")
        return item, delayed

    def finish_files_with_threads_pending(self, item):
        active = dict(id="active", status="open", notes=[note(600, 1)])
        item["discussions"].append(active)
        register_thread(self.monitor, 1, "active", 600)
        token = self.monitor.claim(1, 22)["token"]
        self.monitor.state.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plan = self.monitor.review_passes(1, token, scope="standard")
        batch = tasks.prepare(self.monitor, 1, token, fixture("app"), {})
        for role in ("code", "tests"):
            submit(self.monitor, 1, token, role=role, agent=role, ids=[],
                   coverage={"reviewed": plan["assigned_paths"][role]})
        task = next(t for t in batch["tasks"] if t["role"] == "threads")
        return token, active, task["attempt"]

    def recheck_delayed_publication(self, item, delayed, token):
        item["discussions"].append(delayed)
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["recheck_threads"], [delayed["id"]])
        thread = next(d for d in snap["discussions"] if d["id"] == delayed["id"])
        self.monitor.update_thread(1, token, thread["id"], seen_at=thread["seen_at"], verdict=dict(
            status="unverified", evidence="Missing trace", remaining="Need a trace"))
        return snap

    def test_unverified_coordinator_recheck_joins_the_original_thread_retry(self):
        item, delayed = self.delayed_publication()
        token, active, attempt = self.finish_files_with_threads_pending(item)
        self.monitor.interrupt(1, token, attempt)
        self.recheck_delayed_publication(item, delayed, token)
        self.monitor.release(1, token)
        resumed = self.monitor.start(1)
        passes = resumed["review_plan"]["passes"]
        self.assertEqual(passes["thread_ids"], [active["id"], delayed["id"]])
        self.assertEqual(passes["passive_threads"], [delayed["id"]])
        token = resumed["token"]
        reports = {d["id"]: dict(status="unchanged", seen_at=d["seen_at"],
                                 remaining="original trigger", evidence="trace at latest")
                   for d in resumed["discussions"] if d["id"] in passes["thread_ids"]}
        submit(self.monitor, 1, token, role="threads", agent="worker", findings=[],
               thread_verdicts=reports)
        done = self.monitor.complete(1, 22, token, self.monitor.show(1, token)["threads_at"])
        self.assertEqual(done["completeness"], "complete")
        self.assertEqual(queue_view(self.monitor)["thread_checks"]["verified"], 2)

    def check_delayed_publication(self, *, waive_threads):
        item, delayed = self.delayed_publication()
        if waive_threads:
            token, active, _ = self.finish_files_with_threads_pending(item)
            self.monitor.release(1, token, ended_roles=["threads"])
            active["status"] = "resolved"
            resumed = self.monitor.start(1)
            token = resumed["token"]
            self.assertEqual(resumed["waived_roles"], ["threads"])
            self.assertEqual(resumed["next_action"], "reconcile")
        else:
            token = self.monitor.claim(1, 22)["token"]
            submit_passes(self.monitor, token)
        item["discussions"].append(delayed)
        snap = self.monitor.show(1, token)
        expected = ["code", "tests"] + (["threads"] if waive_threads else [])
        self.assertEqual(snap["review_plan"]["passes"]["required"], expected)
        self.assertFalse(snap["pending_publications"])
        self.assertEqual(snap["recheck_threads"], [delayed["id"]])
        with self.assertRaisesRegex(ValueError, "recheck: " + delayed["id"]):
            self.monitor.complete(1, 22, token, snap["threads_at"])
        reconcile_threads(self.monitor, token)
        self.monitor.complete(1, 22, token, snap["threads_at"])
        self.assertFalse(self.summary()["review_needed"])

    def test_unverified_recheck_without_a_threads_assignment_is_partial(self):
        item, delayed = self.delayed_publication()
        token = self.monitor.claim(1, 22)["token"]
        submit_passes(self.monitor, token)
        snap = self.recheck_delayed_publication(item, delayed, token)
        self.assertNotIn("threads", snap["review_plan"]["passes"]["required"])
        done = self.monitor.complete(1, 22, token, snap["threads_at"])
        self.assertEqual(done["outcome"], "partial")
        body = item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Threads | ⚠️ Не проверено 1 |", body)

    def test_new_reply_after_release_rechecks_all_open_discussions(self):
        rows = [{"id": name, "status": "open", "notes": [note(i, 1)]}
                for i, name in enumerate(("same", "outdated"), 1)]
        item = self.api.add(1, discussions=rows)
        for row in rows:
            register_thread(self.monitor, 1, row["id"], row["notes"][0]["id"])
        self.finish()
        item["version"] = version(21, head="amended")
        token = self.monitor.claim(1, 21)["token"]
        passes = self.monitor.review_passes(1, token, scope="standard")
        inspected = self.monitor.show(1, token)["discussions"]
        fixed = dict(status="fixed", evidence="guard on amended head", remaining=None)
        verdicts = {d["id"]: {**fixed, "seen_at": d["seen_at"]} for d in inspected
                    if d["agent_created"]}
        rows[1]["notes"].append(note(3, 2, body="Does the guard cover this caller?"))
        saved = submit(self.monitor, 1, token, role="threads", agent="t",
                       findings=[], thread_verdicts=verdicts)
        self.assertEqual(saved["recheck_threads"], ["outdated"])
        for role in ("code", "tests"):
            submit(self.monitor, 1, token, role=role, agent=role, findings=[],
                   coverage={"reviewed": passes["assigned_paths"][role]})
        snap = self.monitor.show(1, token)
        with self.assertRaisesRegex(ValueError, "recheck: outdated"):
            self.monitor.complete(1, 21, token, snap["threads_at"])
        self.assertEqual(self.monitor.state.checkpoint(1)["version"]["id"], 20)
        self.assertEqual(queue_view(self.monitor)["thread_checks"]["verified"], 1)
        self.monitor.release(1, token)
        self.assertEqual(queue_view(self.monitor)["thread_checks"]["verified"], 1)
        token = self.monitor.claim(1, 21)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], ["outdated", "same"])
        self.assertEqual(set(snap["review_plan"]["passes"]["results"]), {"code", "tests"})
        seen = {d["id"]: d.get("seen_at") for d in snap["discussions"]}
        verdicts["outdated"] = dict(status="partial", evidence="second caller at head",
                                    remaining="guard covers only first caller",
                                    seen_at=seen["outdated"])
        submit(self.monitor, 1, token, role="threads", agent="t2",
               findings=[], thread_verdicts=verdicts)
        self.assertEqual(snap["pending_resolutions"], ["same"])
        with self.assertRaisesRegex(ValueError, "resolve fixed threads.*same"):
            self.monitor.complete(1, 21, token, snap["threads_at"])
        with self.assertRaisesRegex(ValueError, "pending fixed"):
            self.monitor.complete(1, 21, token, snap["threads_at"], keep_open=["outdated"])
        self.monitor.complete(1, 21, token, snap["threads_at"], keep_open=["same"])
        self.assertEqual(len(item["discussions"]), 2)
        self.assertEqual(self.summary()["outstanding_agent_threads"], ["outdated", "same"])
        self.assertEqual(self.monitor.state.checkpoint(1)["version"]["id"], 21)
        self.assertFalse(self.summary()["review_needed"])
        rows[0]["notes"].append(note(4, 2, body="What about retries?"))
        self.assertEqual(self.summary()["action"], "follow_up")
        token = self.monitor.claim(1, 21)["token"]
        self.assertEqual(self.monitor.show(1, token)["review_plan"]["passes"]["thread_ids"],
                         ["same", "outdated"])

    def test_completed_review_with_a_missed_resolution_gets_only_follow_up(self):
        thread = dict(id="ours", status="open", notes=[note(1, 1)])
        self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        # Older monitors acknowledged the discussion even if resolve was skipped.
        seen = self.monitor.show(1)["discussions"][0]["seen_at"]
        with self.db:
            save_verdict(self.monitor.state, 1, "ours", seen, dict(
                status="fixed", evidence="guard at head", remaining=None))
        self.assertEqual(self.summary()["action"], "follow_up")
        token = self.monitor.claim(1, 20)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["recheck_threads"], [])
        self.assertEqual(snap["pending_resolutions"], ["ours"])
        thread["status"] = "resolved"
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["pending_resolutions"], [])
        result = self.monitor.complete(1, 20, token, snap["threads_at"])
        self.assertIsNotNone(result["completion_note_id"])
        self.assertFalse(self.summary()["review_needed"])

    def test_baseline_drafts_own_and_revisions(self):
        first = self.api.add(1)
        second = self.api.add(2, draft=True)
        self.api.add(3, author={"id": 1})
        self.api.add(4, state="closed")
        result = self.queue.scan()
        self.assertTrue(result["initial_scan"])
        self.assertEqual(
            [(i["iid"], i["reason"], i["review_needed"]) for i in result["merge_requests"]],
            [(1, "baseline", False), (3, "own_mr", False)],
        )
        self.assertTrue(
            self.queue.scan(review_existing=True)["merge_requests"][0]["review_needed"]
        )
        second["draft"] = False
        first["version"] = version(21, head="c")
        res = self.queue.scan(summary=True)
        self.assertFalse(res["initial_scan"])
        changed, ready, own = res["merge_requests"]
        self.assertEqual((changed["reason"], ready["reason"]), ("changed", "new"))
        self.assertEqual(changed["action"], "full_review")
        self.assertTrue(changed["review_needed"] and ready["review_needed"])
        self.assertEqual(changed["checkpoint"]["version"]["id"], 20)
        self.assertFalse(own["review_needed"])
        self.assertNotIn("discussions", changed)
        with self.assertRaisesRegex(ValueError, "scan again"):
            self.monitor.complete(1, 20)
        self.finish()
        first["discussions"].append({"id": "abc", "status": "open", "notes": [note(3, 5)]})
        self.assertFalse(self.queue.scan()["merge_requests"][0]["review_needed"])
        first["version"] = version(22, base="d", head="c")
        self.assertTrue(self.queue.scan()["merge_requests"][0]["review_needed"])

    def test_partial_read_or_interrupted_review_does_not_consume_work(self):
        self.api.add(1)
        item = self.api.add(2)
        with unittest.mock.patch.object(
            self.api, "review_snapshot",
            side_effect=[self.api.review_snapshot(1), OSError("offline")]
        ):
            with self.assertRaises(OSError):
                self.queue.scan()
        item["version"] = None
        self.assertEqual(
            [x["reason"] for x in self.queue.scan()["merge_requests"]],
            ["baseline", "diff_pending"],
        )
        item["version"] = version(30)
        for _ in range(2):
            self.assertEqual(self.queue.scan()["merge_requests"][1]["reason"], "new")

    def test_include_own_uses_the_same_initial_baseline_and_draft_filter(self):
        self.api.add(1, author={"id": 1})
        draft = self.api.add(2, author={"id": 1}, draft=True)
        first = self.queue.scan(include_own=True)["merge_requests"]
        self.assertEqual([(mr["iid"], mr["reason"]) for mr in first], [(1, "baseline")])
        draft["draft"] = False
        ready = self.queue.scan(summary=True, review_existing=True, include_own=True)
        self.assertEqual([mr["action"] for mr in ready["merge_requests"]], ["full_review"] * 2)

    def test_partial_poll_returns_other_work_and_retries_the_failed_mr(self):
        self.api.add(1)
        self.finish()
        self.summary()  # Initialize the queue before simulating a partial inventory.
        self.api.add(2)
        with patch.object(self.api, "discussions", side_effect=TimeoutError("timeout")):
            poll = self.queue.scan(summary=True)
        self.assertEqual(poll["errors"], [{"iid": 1, "reference": "!1", "error": "timeout"}])
        self.assertEqual(
            [(mr["iid"], mr["action"]) for mr in poll["merge_requests"]], [(2, "full_review")]
        )
        next_poll = self.queue.scan(summary=True)
        self.assertFalse(next_poll["errors"])
        self.assertEqual([mr["iid"] for mr in next_poll["merge_requests"]], [1, 2])

    def test_enable_own_after_existing_scan_and_follow_up_on_our_publications(self):
        thread = {"id": "agent", "status": "open", "notes": [note(1, 1)]}
        manual = {"id": "manual", "status": "open", "notes": [note(2, 1)]}
        self.api.add(1, author={"id": 1}, discussions=[thread, manual])
        self.assertEqual(self.summary()["reason"], "own_mr")

        def action():
            return self.queue.scan(summary=True, include_own=True)["merge_requests"][0]["action"]

        self.assertEqual(action(), "full_review")
        register_thread(self.monitor, 1, "agent", 1)
        self.finish()
        manual["notes"].append(note(3, 1))
        self.assertIsNone(action())
        thread["notes"].append(note(4, 1, body="Reply from the MR author"))
        self.assertEqual(action(), "follow_up")
        self.assertEqual(self.monitor.show(1)["changed_agent_threads"], ["agent"])
        self.assertIsNone(self.summary()["action"])
        thread["status"] = "resolved"
        self.assertIsNotNone(self.finish("follow_up")["completion_note_id"])
        self.assertIsNone(action())

    def test_manual_review_shares_state_and_thread_ownership(self):
        item = self.api.add(1)
        item["discussions"] = [
            {"id": d, "status": "open", "notes": [note(n, author)]}
            for d, n, author in (("ours", 91, 1), ("manual", 93, 1), ("theirs", 95, 4))
        ]
        register_thread(self.monitor, 1, "ours", 91)
        self.finish()
        snapshot = self.monitor.show(1)
        self.assertEqual(snapshot["reason"], "reviewed")
        self.assertFalse(snapshot["review_needed"])
        self.assertIsNone(snapshot["action"])
        self.assertEqual(snapshot["checkpoint"]["version"], item["version"])
        row = self.queue.scan()["merge_requests"][0]
        self.assertEqual(row["reason"], "reviewed")
        self.assertEqual([d["agent_created"] for d in row["discussions"]],
                         [True, False, False])
        self.assertTrue(row["checkpoint"]["report_omitted"])
        self.api.scope = "host/11/1"
        other = Monitor(ori_monitor(self.api, self.db)).scan()["merge_requests"][0]
        self.assertEqual(other["reason"], "baseline")
        self.assertFalse(any(d["agent_created"] for d in other["discussions"]))

    def test_scan_does_not_replay_a_stale_discussion_after_manual_followup(self):
        thread = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[thread])
        self.api.add(2)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.db"
        scanner = ori_monitor(self.api, self.enterContext(journal(path)))
        manual = ori_monitor(self.api, self.enterContext(journal(path, timeout=0)))
        register_thread(manual, 1, "ours", 1)
        self.monitor = manual
        self.finish()
        snapshot = self.api.pin_revision

        def finish_during_scan(iid, **kwargs):
            if iid == 2:
                self.assertFalse(scanner.db.in_transaction)
                thread["notes"].append(note(len(thread["notes"]) + 1, 2))
                self.finish("follow_up")
            return snapshot(iid, **kwargs)

        for summary in (True, False):
            with self.subTest(summary=summary):
                with patch.object(self.api, "pin_revision", side_effect=finish_during_scan):
                    Monitor(scanner).scan(summary=summary)
                current = manual.show(1)
                self.assertEqual(current["reason"], "reviewed")
                self.assertEqual(current["discussions"][0]["verdict"]["status"], "unchanged")

    def test_scan_and_show_hold_only_the_mr_lock_during_snapshot(self):
        self.api.add(1)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.db"
        monitor = ori_monitor(self.api, self.enterContext(journal(path)))
        snapshot = self.api.pin_revision

        def check_lock(iid, **kwargs):
            self.assertFalse(monitor.db.in_transaction)
            with (monitor.state.lock_dir / digest([monitor.scope, iid])).open("a") as guard:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return snapshot(iid, **kwargs)

        with patch.object(self.api, "pin_revision", side_effect=check_lock):
            monitor.show(1)
            Monitor(monitor).scan()

    def test_gitlab_requests_leave_the_journal_writable_for_another_mr(self):
        self.api.add(1)
        self.api.add(2)
        with (tempfile.TemporaryDirectory() as temp,
              journal(Path(temp) / "monitor.db") as db,
              journal(Path(temp) / "monitor.db", timeout=0) as other):
            owner = ori_monitor(self.api, db)
            peer = ori_monitor(self.api, other)
            token = owner.claim(1, 20)["token"]
            submit_passes(owner, token)
            peer_token = peer.claim(2, 20)["token"]

            def checked(request):
                def during_request(first, *args, **kwargs):
                    if first != 2:
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(peer.show(2, peer_token)["reason"], "in_progress")
                    return request(first, *args, **kwargs)
                return during_request

            # Use a second connection during each call, without relying on sleeps.
            with (patch.object(self.api, "pin_revision",
                               side_effect=checked(self.api.pin_revision)),
                  patch.object(self.api, "post", side_effect=checked(self.api.post)),
                  patch.object(self.api, "post_note", side_effect=checked(self.api.post_note))):
                tid = publish(owner, token, {
                    "finding": {"priority": "medium", "body": "Finding"},
                })["discussion"]
                snap = owner.show(1, token)
                seen = snap["discussions"][0]["seen_at"]
                owner.update_thread(1, token, tid, "Answer", seen_at=seen)
                seen = owner.show(1, token)["discussions"][0]["seen_at"]
                owner.update_thread(1, token, tid, seen_at=seen, verdict=dict(
                    status="fixed", evidence="guard at head", remaining=None))
                with patch.object(self.api, "post", return_value=self.api.discussion(1, tid)):
                    with self.assertRaisesRegex(ValueError, "did not confirm"):
                        owner.update_thread(1, token, tid)
                self.assertEqual(owner.show(1, token)["pending_resolutions"], [tid])
                owner.update_thread(1, token, tid)
                snap = owner.show(1, token)
                result = owner.complete(1, 20, token, snap["threads_at"])
                self.assertIsNotNone(result["completion_note_id"])

    def test_manual_and_scheduled_claims_have_one_owner(self):
        self.api.add(1)
        together = threading.Barrier(2)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "monitor.db"

            def start():
                with journal(path) as db:
                    monitor = ori_monitor(self.api, db)
                    together.wait(timeout=5)
                    return monitor.claim(1, 20)

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: start(), range(2)))
            winner, other = sorted(results, key=lambda row: not row["claimed"])
            self.assertTrue(winner["claimed"])
            self.assertEqual(other, {"claimed": False, "reason": "in_progress"})
            token = winner["token"]
            with journal(path) as db:
                monitor = ori_monitor(self.api, db)
                self.assertEqual(monitor.show(1, token)["reason"], "in_progress")
                status = monitor.show(1)
                self.assertEqual(status["reason"], "in_progress")
                self.assertFalse(status["review_needed"])
                self.assertGreater(status["claim_expires_at"], 0)
                self.assertNotIn(token, json.dumps(status))
                mr = Monitor(monitor).scan()["merge_requests"][0]
                self.assertFalse(mr["review_needed"])
                self.assertNotIn(token, json.dumps(mr))
                for bad_token in (None, "another"):
                    with self.assertRaises(ValueError):
                        monitor.complete(1, 20, bad_token)
                self.assertFalse(monitor.claim(1, 20, again=True)["claimed"])
                submit_passes(monitor, token)
                monitor.complete(1, 20, token, monitor.show(1, token)["threads_at"])
                self.assertEqual(monitor.claim(1, 20), {"claimed": False, "reason": "reviewed"})
                self.assertTrue(monitor.claim(1, 20, again=True)["claimed"])

    def test_empty_passes_require_equal_trees_and_an_unchanged_incremental_base(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        with patch("ori.mr.review.passes.subprocess.check_output", side_effect=[b"x", b"y"]):
            with self.assertRaisesRegex(ValueError, "empty diff"):
                self.monitor.review_passes(1, token, scope="empty")
        with patch("ori.mr.review.passes.subprocess.check_output", return_value=b"x") as diff:
            self.assertEqual(self.monitor.review_passes(1, token, scope="empty")["required"], [])
            self.assertEqual([c.args[0][-1] for c in diff.call_args_list], ["a^{tree}", "b^{tree}"])
        self.monitor.complete(1, 20, token, self.monitor.show(1, token)["threads_at"])
        item["version"] = version(21, base="c")
        token = self.monitor.claim(1, 21)["token"]
        with self.assertRaisesRegex(ValueError, "rebase"):
            self.monitor.review_passes(1, token, scope="empty")
        self.assertEqual(
            self.monitor.review_passes(1, token, scope="standard")["required"], ["code", "tests"]
        )

    def test_empty_amend_requires_a_verdict_for_the_authors_reply(self):
        thread = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        item = self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        item["version"] = version(21, head="amended")
        thread["notes"].append(note(2, 2, body="Does the guard fix this?"))
        token = self.monitor.claim(1, 21)["token"]
        with patch("ori.mr.review.passes.subprocess.check_output", return_value=b"same tree"), \
                patch("ori.mr.review.passes.changed_files", return_value=[]):
            plan = self.monitor.review_passes(1, token, scope="empty")
            self.assertEqual(plan["required"], ["threads"])
        snap = self.monitor.show(1, token)
        self.assertEqual(plan["thread_ids"], ["ours"])
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            self.monitor.complete(1, 21, token, snap["threads_at"])
        review_thread(self.monitor, token, "ours", "same tree", "guard missing")
        self.monitor.complete(1, 21, token, snap["threads_at"])
        self.assertFalse(self.summary()["review_needed"])

    def test_previously_stopped_review_resumes_with_saved_passes(self):
        self.api.add(1)
        first = self.queue.take_next(review_existing=True)
        token = first["token"]
        self.monitor.review_passes(1, token, scope="kernel")
        submit(self.monitor, 1, token, role="code", agent="prod",
               findings=[], coverage={"reviewed": ["replica.c"]})

        # A stopped revision in an existing journal has both a claim and a stop record.
        plan = self.monitor.show(1, token)["review_plan"]
        plan["blocked_roles"] = ["kernel"]
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS policy_stops "
                            "(scope, iid, revision, plan, blocked, notified)")
            self.db.execute("INSERT INTO policy_stops VALUES (?, 1, ?, ?, 1, 0)",
                            (self.api.scope, digest(first["version"]), json.dumps(plan)))
            self.db.execute("UPDATE claims SET plan=? WHERE token=?", (json.dumps(plan), token))
        self.assertEqual(self.monitor.start(1, 20, again=True)["reason"], "in_progress")
        self.monitor.release(1, token)

        monitor = ori_monitor(self.api, self.db)
        resumed = Monitor(monitor).take_next()
        self.assertEqual(resumed["prior_reason"], "unfinished")
        self.assertEqual(resumed["review_plan"]["passes"], plan["passes"])
        self.assertEqual(resumed["ready_roles"], ["tests", "kernel"])
        token = resumed["token"]
        with self.assertRaisesRegex(ValueError, "missing reviewer results"):
            monitor.complete(1, 20, token, resumed["threads_at"])
        submit(monitor, 1, token, role="tests", agent="tests",
               findings=[], coverage={"reviewed": ["notes.md"]})
        monitor.release(1, token)

        manual = monitor.start(1)
        self.assertEqual(manual["ready_roles"], ["kernel"])
        submit(monitor, 1, manual["token"], role="kernel", agent="kernel", findings=[],
               coverage={"reviewed": ["replica.c"]})
        monitor.complete(1, 20, manual["token"], manual["threads_at"])
        self.assertEqual(Monitor(monitor).take_next()["reason"], "no_work")

    def test_next_after_expiry_keeps_incremental_scope(self):
        item = self.api.add(1)
        self.finish()
        item["version"] = version(21, head="amended")
        token = self.monitor.start(1)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        with patch("ori.mr.review.session.time.time", return_value=10**10):
            resumed = self.queue.take_next()
            self.assertEqual(resumed["prior_reason"], "unfinished")
            self.assertEqual(resumed["action"], "incremental_review")
            self.assertEqual(resumed["previous_version"], version(20))
            self.assertEqual(resumed["ready_roles"], ["code", "tests"])
            self.assertFalse(self.monitor.release(1, token)["released"])
            submit_passes(self.monitor, resumed["token"])
            self.monitor.complete(1, 21, resumed["token"], resumed["threads_at"])
        self.assertEqual(self.summary()["reason"], "reviewed")

    def test_unversioned_database_is_left_untouched(self):
        with self.db:
            self.db.execute("PRAGMA user_version = 0")
            self.db.execute("INSERT INTO initialized VALUES ('keep')")
        with self.assertRaisesRegex(CheckError, "unsupported journal schema 0"):
            with self.db:
                database.ensure(self.db, "app", create=True)
        self.assertEqual(self.db.execute("SELECT scope FROM initialized").fetchall(), [("keep",)])

    def test_resuming_keeps_original_assignment_and_candidate_ids(self):
        self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="replica.c", cause="lag check removed",
                       trigger="lagging replica", effect="stale read", evidence=["head: read"])
        submit(self.monitor, 1, token, role="code", agent="worker", findings=[finding],
               coverage={"reviewed": ["replica.c"]})
        submit(self.monitor, 1, token, role="tests", agent="tester", findings=[],
               coverage={"reviewed": []})
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 20)["token"]
        saved = self.monitor.review_passes(1, token, scope="standard")
        self.assertEqual(saved["required"], ["code", "tests"])
        self.assertEqual(saved["next_action"], "triage")
        self.assertEqual(saved["pending_candidates"], ["O-1"])
        entry = self.monitor.journal(1)["entries"]["O-1"]
        self.assertEqual(entry["id"], "O-1")

    def test_concurrent_next_polls_share_work_and_resume_partial_results(self):
        self.api.add(1)
        self.api.add(2)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "queue.db"
        together = threading.Barrier(3)

        def poll(worker):
            with journal(path) as db:
                monitor = ori_monitor(self.api, db)
                together.wait(timeout=5)
                return Monitor(monitor).take_next(worker=worker, review_existing=True)

        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(poll, ("alpha", "beta", "gamma")))
        owners = {r["iid"]: r for r in results if r["claimed"]}
        self.assertEqual(set(owners), {1, 2})
        self.assertEqual([r["reason"] for r in results if not r["claimed"]], ["no_work"])
        self.assertNotEqual(owners[1]["token"], owners[2]["token"])
        peer = ori_monitor(self.api, self.enterContext(journal(path)))
        for iid, owner in owners.items():
            self.assertEqual(owner["next_action"], "plan_passes")
            self.assertIn("threads_at", owner)
            self.assertGreater(owner["claim_expires_at"], 0)
            self.assertFalse(peer.start(iid)["claimed"])
            self.assertEqual(peer.show(iid)["assignment"]["worker"], owner["review_plan"]["worker"])
        token = owners[1]["token"]
        peer.review_passes(1, token, scope="standard")
        submit(peer, 1, token, role="code", agent="e",
               coverage={"reviewed": ["replica.c"]}, findings=[])
        peer.release(1, token)
        resumed = Monitor(peer).take_next(worker="other", review_existing=True)
        self.assertEqual(resumed["iid"], 1)
        self.assertEqual(resumed["ready_roles"], ["tests"])
        self.assertEqual(resumed["completed_roles"], ["code"])
        self.assertEqual(resumed["review_plan"]["worker"], "other")
        self.assertFalse(peer.release(1, token)["released"])

    def test_next_does_not_wait_for_a_slow_gitlab_request_on_another_mr(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "queue.db"
        peer = ori_monitor(self.api, self.enterContext(journal(path)))
        Monitor(peer).scan()
        self.api.add(1)
        self.api.add(2)
        waiting = threading.Event()
        resume = threading.Event()
        original = self.api.discussions

        def delayed(iid):
            if iid == 1:
                waiting.set()
                self.assertTrue(resume.wait(timeout=5))
            return original(iid)

        def take_first():
            with journal(path) as db:
                return Monitor(ori_monitor(self.api, db)).take_next(worker="first")

        with (patch.object(self.api, "discussions", side_effect=delayed),
              ThreadPoolExecutor(1) as pool):
            first = pool.submit(take_first)
            try:
                self.assertTrue(waiting.wait(timeout=5))
                self.assertEqual(Monitor(peer).take_next(worker="second")["iid"], 2)
            finally:
                resume.set()
            self.assertEqual(first.result()["iid"], 1)

    def test_next_can_defer_released_work_for_one_poll_only(self):
        for iid in (1, 2, 3):
            self.api.add(iid)
        first = self.queue.take_next(review_existing=True)
        self.monitor.review_passes(1, first["token"], scope="standard")
        self.monitor.release(1, first["token"])
        with patch.object(self.api, "pin_revision", wraps=self.api.pin_revision) as snapshot:
            third = self.queue.take_next(review_existing=True, skip_iids={1, 2})
            self.assertEqual(third["iid"], 3)
            snapshot.assert_called_once_with(3)
        self.assertFalse(self.queue.take_next(review_existing=True, skip_iids={1, 2})["claimed"])
        resumed = self.queue.take_next(review_existing=True)
        self.assertEqual(resumed["iid"], 1)
        self.assertIn("passes", resumed["review_plan"])

    def test_next_honors_baseline_own_draft_and_pending_filters(self):
        self.api.add(1)
        self.api.add(2, author={"id": 1})
        self.api.add(3, draft=True)
        self.api.add(4, version=None)
        self.assertFalse(self.queue.take_next(include_own=True)["claimed"])
        self.assertFalse(self.queue.take_next()["claimed"])
        with patch.object(self.api, "pin_revision", wraps=self.api.pin_revision) as snapshot:
            first = self.queue.take_next(review_existing=True)
            snapshot.assert_called_once_with(1)
        self.assertEqual(first["iid"], 1)
        self.assertFalse(self.queue.take_next(review_existing=True)["claimed"])
        second = self.queue.take_next(review_existing=True, include_own=True)
        self.assertEqual(second["iid"], 2)
        self.assertEqual(self.queue.take_next(include_own=True)["reason"], "no_work")

    def test_next_skips_stale_ownership_until_release(self):
        self.queue.scan()
        item = self.api.add(1)
        self.api.add(2)
        old = self.monitor.start(1)
        item["version"] = version(21, head="new")
        self.assertEqual(self.queue.take_next()["iid"], 2)
        self.assertFalse(self.queue.take_next()["claimed"])
        self.monitor.release(1, old["token"])
        self.assertEqual(self.queue.take_next()["version"]["id"], 21)

    def test_next_returns_errors_and_continues_to_an_available_mr(self):
        self.api.add(1)
        self.api.add(2)
        with patch.object(self.api, "pin_revision", side_effect=TimeoutError("timeout")):
            with self.assertRaises(TimeoutError):
                self.queue.take_next(review_existing=True)
        self.assertFalse(self.queue.initialized())
        self.queue.scan()
        original = self.api.discussions

        def discussions(iid):
            if iid == 1:
                raise TimeoutError("timeout")
            return original(iid)

        with patch.object(self.api, "discussions", side_effect=discussions):
            result = self.queue.take_next(review_existing=True)
            self.assertEqual(result["iid"], 2)
            self.assertEqual(result["errors"], [{"iid": 1, "reference": "!1", "error": "timeout"}])
            self.assertEqual(
                self.queue.take_next(review_existing=True)["reason"], "incomplete_scan"
            )
        self.assertEqual(self.queue.take_next(review_existing=True)["iid"], 1)

    def test_next_observes_replies_and_routes_the_next_push_from_completion(self):
        thread = dict(id="agent", status="open", notes=[note(1, 1)])
        item = self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "agent", 1)
        self.finish()
        self.assertFalse(self.queue.take_next(review_existing=True)["claimed"])
        thread["notes"].append(note(2, 2))
        follow = self.queue.take_next(worker="first")
        self.assertEqual(follow["action"], "follow_up")
        self.assertEqual(follow["review_plan"]["passes"]["thread_ids"], ["agent"])
        self.assertEqual(follow["next_action"], "dispatch")
        self.monitor.release(1, follow["token"])
        item["version"] = version(21, head="new")
        queued = self.queue.take_next(worker="second")
        self.assertEqual(queued["action"], "incremental_review")
        self.assertEqual(queued["previous_version"], version(20))

    def test_status_tracks_progress_across_workers_without_taking_the_claim(self):
        item = self.api.add(1)
        self.api.add(2, author={"id": 1})
        self.api.add(3, draft=True)
        with patch("ori.mr.review.session.time.time", return_value=100) as now:
            owner = self.monitor.start(1, worker="review-1")["token"]
            self.monitor.review_passes(1, owner, scope="kernel")
            submit(self.monitor, 1, owner, role="code", agent="agent-id",
                   findings=[],
                   coverage={"reviewed": ["replica.c"]})
            peer = ori_monitor(self.api, self.db)
            now.return_value += 600
            busy = queue_view(peer)
            self.assertEqual(busy["expires_at"], 100 + CLAIM_SECONDS)
            self.assertEqual(busy["started_at"], 100)
            self.assertEqual(busy["file_interruptions"], 0)
            self.assertEqual([r["role"] for r in busy["roles"] if r["complete"]], ["code"])
            self.assertEqual([r["role"] for r in busy["roles"]], ["code", "tests", "kernel"])
            self.assertNotIn(owner, json.dumps(busy))
            self.assertNotIn("agent-id", json.dumps(busy))
            self.assertNotIn("review-1", json.dumps(busy))
            self.assertFalse(Monitor(peer).initialized())
            self.monitor.release(1, owner)
            unowned = queue_view(peer)
            self.assertEqual(unowned["reason"], "unfinished")
            self.assertEqual(unowned["file_interruptions"], 0)
            self.assertIsNone(unowned["started_at"])
            peer.start(1, worker="review-2")
            item["version"] = version(21, head="next")
            job = queue_view(self.monitor)
            self.assertFalse(job["current"])
            self.assertEqual((job["state"], job["waiting_for"]), ("waiting", "release"))
            self.assertEqual(job["started_at"], 700)
            self.assertEqual(job["version"], 20)

    def test_status_uses_current_roles_through_retries_and_successive_updates(self):
        thread = dict(id="agent", status="open", notes=[note(1, 1)])
        item = self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "agent", 1)
        token = self.monitor.start(1)["token"]
        submit_passes(self.monitor, token, scope="kernel")
        self.monitor.complete(1, 20, token, self.monitor.show(1, token)["threads_at"])

        for revision in (21, 22):
            item["version"] = version(revision, head=str(revision))
            self.assertEqual(queue_view(self.monitor)["roles"], [])
            token = self.monitor.start(1)["token"]
            self.monitor.review_passes(1, token, scope="standard")
            self.monitor.release(1, token)
            retry = queue_view(self.monitor)
            self.assertEqual([r["role"] for r in retry["roles"]], ["code", "tests", "threads"])
            self.assertFalse(any(r["complete"] for r in retry["roles"]))
            self.finish("incremental_review")
            done = queue_view(self.monitor)
            self.assertTrue(all(r["complete"] for r in done["roles"]))
            self.assertEqual(set(self.monitor.state.checkpoint(1)["passes"]["results"]),
                             {"code", "tests", "threads"})

        thread["notes"].append(note(2, 2))
        self.finish("follow_up")
        self.assertEqual(set(self.monitor.state.checkpoint(1)["passes"]["results"]),
                         {"threads", "code", "tests"})

    def test_status_accepts_claims_without_a_worker_label(self):
        self.api.add(1)
        self.monitor.start(1)
        self.assertEqual(queue_view(self.monitor)["next_action"], "plan_passes")

    def test_start_returns_one_snapshot_and_only_the_ready_round(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(journal(home / "journal"))
        self.monitor = ori_monitor(self.api, db)
        item = self.api.add(1)
        with patch.object(self.api, "pin_revision", wraps=self.api.pin_revision) as snapshot:
            first = self.monitor.start(1)
            snapshot.assert_called_once_with(1)
        self.assertTrue(first["claimed"])
        self.assertEqual(first["version"], item["version"])
        self.assertEqual(first["next_action"], "plan_passes")
        self.assertIn("threads_at", first)
        other = self.monitor.start(1)
        self.assertFalse(other["claimed"])
        self.assertNotIn("token", other)
        token = first["token"]
        plan = self.monitor.review_passes(1, token, scope="kernel")
        self.assertEqual(plan["ready_roles"], ["code", "tests", "kernel"])
        with patch.dict("os.environ", XDG_CONFIG_HOME=str(home)):
            tasks.prepare(self.monitor, 1, token, fixture("app"), {})
        for role in plan["ready_roles"]:
            saved = submit(
                self.monitor, 1, token, role=role, agent=role, ids=[],
                coverage={"reviewed": plan["assigned_paths"][role]},
            )
            if role != "kernel":
                self.assertEqual(saved["next_action"], "wait")
                self.assertEqual(saved["ready_roles"], [])
        self.assertEqual(saved["next_action"], "reconcile")
        self.monitor.release(1, token)
        resumed = self.monitor.start(1, 20)
        self.assertEqual(resumed["pending_roles"], [])
        self.assertEqual(resumed["completed_roles"], ["code", "tests", "kernel"])
        self.assertEqual(resumed["next_action"], "reconcile")
        self.assertEqual(resumed["pending_candidates"], saved["pending_candidates"])

    def test_start_claims_a_baseline_with_consistent_review_fields(self):
        item = self.api.add(1)
        with self.db:
            self.monitor.state.save(item, "baseline")
        result = self.monitor.start(1)
        self.assertTrue(result["claimed"])
        self.assertTrue(result["review_needed"])
        self.assertEqual(result["action"], "full_review")

    def test_explicit_repeat_returns_new_claim_metadata(self):
        self.api.add(1)
        self.finish()
        with patch("ori.mr.review.session.time.time", return_value=200):
            result = self.monitor.start(1, 20, again=True)
        self.assertTrue(result["claimed"])
        self.assertEqual(result["claim_expires_at"], 200 + CLAIM_SECONDS)
        self.assertEqual(result["prior_reason"], "reviewed")
        self.assertNotIn("reason", result)
        self.assertTrue(result["review_needed"])
        self.assertEqual(result["action"], "full_review")

    def test_start_refuses_stale_and_skips_ineligible_or_reviewed_mrs(self):
        item = self.api.add(1, draft=True)
        self.assertFalse(self.monitor.start(1)["claimed"])
        item["draft"] = False
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.monitor.start(1, 19)
        self.finish()
        result = self.monitor.start(1)
        self.assertFalse(result["claimed"])
        self.assertEqual(result["reason"], "reviewed")
        self.assertIn("checkpoint", result)
        self.assertNotIn("token", result)

    def test_passes_survive_release_and_gate_the_final_round(self):
        self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        inspected = self.monitor.show(1, token)["threads_at"]
        with self.assertRaisesRegex(ValueError, "plan-passes"):
            self.monitor.complete(1, 20, token, inspected)
        plan = self.monitor.review_passes(1, token, scope="kernel")
        self.assertEqual(plan["required"], ["code", "tests", "kernel"])

        def record(role, agent, models=None):
            submit(
                self.monitor, 1, token, role=role, agent=agent, models=models, findings=[],
                coverage={"reviewed": plan["assigned_paths"][role]}
            )

        record("kernel", "k", ["model-c"])
        record("kernel", "k")  # An idempotent retry preserves the recorded model.
        with self.assertRaisesRegex(ValueError, "different result"):
            record("kernel", "k", ["model-b"])
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 20)["token"]
        with self.assertRaisesRegex(ValueError, "fresh reviewer"):
            record("code", "k")
        with self.assertRaisesRegex(ValueError, "code, tests"):
            self.monitor.complete(1, 20, token, inspected)
        with self.assertRaisesRegex(ValueError, "model IDs"):
            record("code", "a", ["invalid`id"])
        record("code", "a", ["model-a", "model-b"])
        record("tests", "t")
        self.monitor.complete(1, 20, token, inspected)
        self.assertEqual(
            self.monitor.state.checkpoint(1)["passes"]["results"]["code"]["agent"], "a"
        )
        body = self.api.discussions(1)[0]["notes"][0]["body"]
        self.assertEqual(body.splitlines()[-4], "— LLM Codex · `model-a` · `model-b` · `model-c`")

    def test_candidate_evidence_survives_release_and_replay(self):
        self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        args = dict(role="code", agent="worker-a",
                    coverage={"reviewed": ["replica.c"]})
        finding = dict(location="replica.c:read", cause="lag check removed",
                       trigger="online lagging replica", effect="stale read",
                       evidence=["base:replica.c:read rejects lag",
                                 "head:replica.c:read accepts lag"])
        with self.assertRaisesRegex(ValueError, "findings"):
            submit(self.monitor, 1, token, **args)
        for invalid in (["message"], [dict(finding, evidence=[])], [dict(finding, cause="")]):
            with self.assertRaises(ValueError):
                submit(self.monitor, 1, token, **args, findings=invalid)
        for _ in range(2):
            submit(self.monitor, 1, token, **args, findings=[finding])
        attempt = self.monitor.state.current_claim(1)[1]["issued"]["code"]["attempt"]
        self.monitor.release(1, token)
        fresh = ori_monitor(self.api, self.db)
        token = fresh.claim(1, 20)["token"]
        saved = fresh.show(1, token)["review_plan"]["passes"]["results"]
        self.assertEqual(saved["code"]["findings"], [finding])
        with self.assertRaisesRegex(ValueError, "stale"):
            fresh.review_passes(1, token, attempt=attempt, agent="worker-a", ids=[],
                                coverage=args["coverage"])
        step = submit(fresh, 1, token, role="tests", agent="t", findings=[],
                      coverage={"reviewed": []})
        self.assertNotIn("results", step)
        self.assertNotIn("evidence", json.dumps(step))
        self.assertEqual(step["next_action"], "triage")
        self.assertEqual(self.api.discussions(1), [])
        self.assertEqual(fresh.show(1, token)["pending_candidates"], ["O-1"])
        for invalid in (
            {"O-2": {"status": "rejected", "reason": "typo"}},
            {"O-1": {"status": "rejected", "reason": " "}},
            {"O-1": {"status": "published", "discussion": "missing"}},
            {"O-1": {"status": "duplicate", "candidate": "O-1"}},
        ):
            with self.assertRaises(ValueError):
                fresh.decide(1, token, invalid)
        with self.assertRaisesRegex(ValueError, "O-1"):
            fresh.complete(1, 20, token, fresh.show(1, token)["threads_at"])
        assess(fresh, token, {"O-1": dict(verdict="pending", reason="trace caller")})
        fresh.release(1, token)
        token = fresh.claim(1, 20)["token"]
        with self.assertRaisesRegex(ValueError, "O-1"):
            fresh.complete(1, 20, token, fresh.show(1, token)["threads_at"])
        self.assertIsNone(fresh.state.checkpoint(1))
        self.assertEqual(self.api.discussions(1), [])
        decision = {"O-1": {"status": "rejected", "reason": "caller checks lag"}}
        assess(fresh, token, {"O-1": dict(verdict="rejected", reason="caller checks lag")})
        fresh.complete(1, 20, token, fresh.show(1, token)["threads_at"])
        self.assertEqual(fresh.state.checkpoint(1)["passes"]["decisions"], decision)
        results = fresh.state.checkpoint(1)["passes"]["results"]
        self.assertEqual(results["code"]["findings"], [finding])
        self.assertEqual(results["tests"]["findings"], [])
        compact = Monitor(fresh).scan(summary=True)["merge_requests"][0]["checkpoint"]["passes"]
        self.assertNotIn("findings", compact["results"]["code"])
        self.assertNotIn("decisions", compact)

        self.api.items[1]["version"] = version(21, head="amended")
        claim = fresh.start(1)
        self.assertEqual(claim["previous_version"], version(20))
        self.assertEqual(claim["checkpoint"]["passes"], compact)
        token = claim["token"]
        plan = fresh.review_passes(1, token, scope="standard")
        submit(fresh, 1, token, role="code", agent="worker-d", findings=[finding],
               coverage={"reviewed": plan["assigned_paths"]["code"]})
        current = fresh.show(1, token)
        self.assertEqual(current["checkpoint"]["passes"], compact)
        passes = current["review_plan"]["passes"]
        self.assertEqual(passes["results"]["code"]["findings"], [finding])
        self.assertEqual(passes["paths"], plan["paths"])
        historical = fresh.show(1)["checkpoint"]["passes"]
        self.assertEqual(historical["decisions"], decision)
        self.assertEqual(historical["results"]["code"]["findings"], [finding])

    def test_incomplete_candidates_survive_multiple_pushes_and_scope_changes(self):
        item = self.api.add(1)
        old = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, old, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        submit(self.monitor, 1, old, role="code", agent="worker",
               models=["model"],
               findings=[finding, dict(finding, cause="second"), dict(finding, cause="third")],
               coverage={"reviewed": ["replica.c"]})
        assess(self.monitor, old, {
            "O-2": dict(verdict="rejected", reason="guarded"),
            "O-3": dict(verdict="pending", reason="missing trace"),
        })
        item["version"] = version(21, head="next")
        self.monitor.release(1, old)
        token = self.monitor.claim(1, 21)["token"]
        self.monitor.release(1, token)  # No assignment yet.
        item["version"] = version(22, head="final")
        fresh = ori_monitor(self.api, self.db)
        token = fresh.claim(1, 22)["token"]
        passes = fresh.review_passes(1, token, scope="standard")
        self.assertEqual(passes["completed_roles"], [])
        carried = passes["carried_candidates"]
        self.assertEqual(set(carried), {"O-1", "O-3"})
        self.assertEqual(carried["O-1"], dict(
            role="code", slot="code", agent="worker", models=["model"], version=version(20),
            finding=finding, reason="checked the caller"))
        self.assertEqual(carried["O-3"]["reason"], "missing trace")
        submit_passes(fresh, token)
        snap = fresh.show(1, token)
        with self.assertRaisesRegex(ValueError, "O-1"):
            fresh.complete(1, 22, token, snap["threads_at"])
        assess(fresh, token, {k: dict(verdict="rejected", reason="fixed on v22") for k in carried})
        fresh.complete(1, 22, token, snap["threads_at"])
        row = Monitor(fresh).scan(summary=True)["merge_requests"][0]
        self.assertNotIn("carried_candidates", row["checkpoint"]["passes"])
        result = stats.report([self.db])
        self.assertEqual(result["reviews"]["plans"], 2)
        self.assertEqual(result["reviews"]["finished"], 1)
        self.assertEqual(result["roles"]["code"]["observations"], 3)
        self.assertEqual(result["roles"]["code"]["rejected"], 3)

    def test_stats_keep_one_sample_across_resume_and_group_confirmed_causes(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        plan = self.monitor.review_passes(1, token, scope="kernel")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["private"])
        for role in plan["required"]:
            count = dict(code=2, kernel=1, tests=1)[role]
            submit(self.monitor, 1, token, role=role, agent=role,
                   findings=[dict(finding, location=str(i)) for i in range(count)],
                   coverage={"reviewed": plan["assigned_paths"][role]})
            if role == "code":
                self.monitor.release(1, token)
                partial = stats.report([self.db])
                self.assertEqual(partial["roles"]["code"]["observations"], 2)
                self.assertEqual(partial["reviews"]["finished"], 0)
                token = self.monitor.start(1)["token"]
        assess(self.monitor, token, {
            "O-1": dict(verdict="duplicate", duplicate_of="O-4"),
            "O-2": dict(verdict="rejected", reason="guarded"),
        })
        first = dict(finding=dict(priority="high", blocker=True, body="first"))
        shared = self.approve(token, "O-4", first)["discussion"]
        self.approve(token, "O-3", dict(finding=dict(priority="medium", body="second")))
        self.monitor.complete(1, 20, token, self.monitor.show(1, token)["threads_at"])
        result = stats.report([self.db])
        self.assertEqual(result["reviews"], dict(plans=1, finished=1, published=2, blockers=1))
        self.assertEqual(result["overlap"], {"code,kernel": 1, "tests": 1})
        self.assertEqual(result["roles"]["code"]["rejected"], 1)
        self.assertEqual(result["roles"]["code"]["blockers"], 1)
        self.assertEqual(result["roles"]["tests"]["solo"], 1)
        self.assertEqual(result["roles"]["kernel"]["solo"], 0)
        self.assertNotIn("private", json.dumps(result))

        item["version"] = version(21, head="next")
        token = self.monitor.start(1)["token"]
        submit_passes(self.monitor, token)
        snap = self.monitor.show(1, token)
        seen = next(d["seen_at"] for d in snap["discussions"] if d["id"] == shared)
        self.monitor.update_thread(1, token, shared, seen_at=seen,
                                   verdict=dict(status="fixed", evidence="guard", remaining=None))
        self.monitor.update_thread(1, token, shared)
        self.monitor.complete(1, 21, token, self.monitor.show(1, token)["threads_at"])
        later = stats.report([self.db])
        self.assertEqual(later["reviews"]["finished"], 2)
        self.assertEqual(later["overlap"], result["overlap"])
        self.assertEqual(later["verdicts"], {"fixed": 1, "unchanged": 1})

    def approve(self, token, key, payload):
        inspected = self.monitor.show(1, token)["discussion_at"]
        publication.confirm(self.monitor, 1, token, inspected, key, "Allowed by policy", payload)
        return publication.publish_ready(self.monitor, 1, token)

    def test_confirmed_publication_disappears_before_completion(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        plan = self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        for role in plan["required"]:
            submit(self.monitor, 1, token, role=role, agent=role,
                   findings=[finding] if role == "code" else [],
                   coverage={"reviewed": plan["paths"]})
        payload = {"finding": {"priority": "high", "body": "confirmed finding"}}
        assess(self.monitor, token)
        tid = self.approve(token, "O-1", payload)["discussion"]
        item["discussions"].clear()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.monitor.decide(1, token, {"O-1": dict(status="duplicate", discussion=tid)})
        with self.assertRaises(ValueError):
            self.monitor.decide(1, token, {"O-1": dict(status="published", discussion=tid)})
        self.assertEqual(publication.publish_ready(self.monitor, 1, token), {})
        snap = self.monitor.show(1, token)
        result = self.monitor.complete(1, 20, token, snap["threads_at"])
        self.assertEqual(result["missing_agent_threads"], [tid])
        self.assertIsNone(result["completion_note_id"])
        self.assertEqual(self.summary()["action"], "follow_up")
        self.assertEqual(item["discussions"], [])

    def test_duplicate_must_match_the_inspected_discussion_before_decide(self):
        thread = dict(id="human", status="open", notes=[note(1, 2)])
        self.api.add(1, discussions=[thread])
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        submit(self.monitor, 1, token, role="code", agent="e",
               findings=[finding], coverage={"reviewed": ["replica.c"]})
        assess(self.monitor, token)
        row = dict(status="duplicate", discussion="human")
        decisions = {"O-1": row}
        with self.assertRaisesRegex(ValueError, "discussion_at"):
            self.monitor.decide(1, token, decisions)
        row["discussion_at"] = self.monitor.show(1, token)["discussions"][0]["discussion_at"]
        thread["notes"][0]["body"] = "different cause"
        with self.assertRaisesRegex(ValueError, "discussion_at"):
            self.monitor.decide(1, token, decisions)
        current = self.monitor.show(1, token)
        self.assertEqual(current["pending_candidates"], ["O-1"])
        row["discussion_at"] = current["discussions"][0]["discussion_at"]
        for _ in range(2):
            self.assertEqual(self.monitor.decide(1, token, decisions)["pending_candidates"], [])
        thread["notes"].append(note(2, 2))
        with self.assertRaisesRegex(ValueError, "independent"):
            self.monitor.decide(1, token, decisions)
        self.assertEqual(self.monitor.show(1, token)["pending_candidates"], ["O-1"])

    def test_resolution_alone_invalidates_a_gitlab_duplicate(self):
        thread = dict(id="human", status="open", notes=[note(1, 2)])
        self.api.add(1, discussions=[thread])
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        submit(self.monitor, 1, token, role="code", agent="e",
               findings=[finding], coverage={"reviewed": ["replica.c"]})
        for state in ("resolved", "open"):
            assess(self.monitor, token)
            inspected = self.monitor.show(1, token)["discussions"][0]
            decision = dict(status="duplicate", discussion="human",
                            discussion_at=inspected["discussion_at"])
            self.monitor.decide(1, token, {"O-1": decision})
            thread["status"] = state
            self.assertEqual(self.monitor.show(1, token)["pending_candidates"], ["O-1"])

    def test_duplicate_requires_unchanged_visible_discussion_through_completion(self):
        thread = dict(id="human", status="resolved", notes=[note(1, 2, system=True)])
        item = self.api.add(1, discussions=[thread])
        token = self.monitor.claim(1, 20)["token"]
        plan = self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        for role in plan["required"]:
            submit(self.monitor, 1, token, role=role, agent=role,
                   findings=[finding, dict(finding, cause="second")] if role == "code" else [],
                   coverage={"reviewed": plan["paths"]})
        decisions = {"O-1": dict(discussion="human"),
                     "O-2": dict(verdict="duplicate", duplicate_of="O-1")}
        assess(self.monitor, token, {"O-2": decisions["O-2"]})
        link = {"O-1": dict(status="duplicate", discussion="human")}
        with self.assertRaisesRegex(ValueError, "confirmed duplicate"):
            self.monitor.decide(1, token, link)
        thread["notes"].append(note(2, 2))
        current = self.monitor.show(1, token)
        link["O-1"]["discussion_at"] = current["discussions"][0]["discussion_at"]
        self.monitor.decide(1, token, link)
        thread["notes"].append(note(3, 2, system=True))
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["pending_candidates"], [])
        thread["notes"][1]["body"] = "different cause"
        with self.assertRaisesRegex(ValueError, "pending candidate"):
            self.monitor.complete(1, 20, token, snap["threads_at"])
        current = self.monitor.show(1, token)
        self.assertEqual(current["pending_candidates"], list(decisions))
        assess(self.monitor, token, decisions)
        self.monitor.release(1, token)
        item["discussions"].clear()
        token = self.monitor.claim(1, 20)["token"]
        assess(self.monitor, token, {key: dict(verdict="rejected") for key in decisions})
        self.monitor.complete(1, 20, token, snap["threads_at"])

    def test_changed_duplicate_is_carried_after_push(self):
        item = self.api.add(1, discussions=[dict(id="human", status="open", notes=[note(1, 2)])])
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        submit(self.monitor, 1, token, role="code", agent="e",
               findings=[finding], coverage={"reviewed": ["replica.c"]})
        assess(self.monitor, token, {"O-1": dict(discussion="human")})
        item["version"] = version(21, head="c")
        item["discussions"][0]["notes"].append(note(2, 3))
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 21)["token"]
        plan = self.monitor.review_passes(1, token, scope="standard")
        self.assertIn("O-1", plan["carried_candidates"])

    def test_candidate_batch_checks_receipts_and_rejects_cycles(self):
        self.monitor.state.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api.add(1, discussions=[dict(id="human", status="resolved", notes=[note(1, 2)])])
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        finding = dict(location="a", cause="b", trigger="c", effect="d", evidence=["e"])
        submit(self.monitor, 1, token, role="code", agent="e",
               findings=[finding, dict(finding, cause="second"),
                         dict(finding, cause="third")],
               coverage={"reviewed": ["replica.c"]})
        rows = {"O-1": dict(verdict="duplicate", duplicate_of="O-2"),
                "O-2": dict(verdict="duplicate", duplicate_of="O-1"),
                "O-3": dict(discussion="human")}
        with self.assertRaisesRegex(CheckError, "confirmed primary"):
            assess(self.monitor, token, rows)
        current = self.monitor.state.current_claim(1)[1]
        self.monitor.interrupt(1, token, current["assessor"]["attempt"])
        with self.assertRaisesRegex(ValueError, "confirmed|confirmation"):
            self.monitor.decide(1, token, {"O-2": dict(status="published", discussion="human")})
        submit(self.monitor, 1, token, role="tests", agent="tests", findings=[],
               coverage={"reviewed": ["notes.md"]})
        assess(self.monitor, token, {"O-1": rows["O-1"]})
        self.approve(token, "O-2", {"finding": dict(priority="high", body="bug")})
        self.assertEqual(self.monitor.show(1, token)["pending_candidates"], [])

    def test_pass_receipts_use_the_journal_and_require_a_coverage_or_thread_report(self):
        passes = {"required": ["code"], "results": {}, "paths": ["file"]}
        with self.assertRaisesRegex(ValueError, "findings"):
            mr_passes.record(passes, "code", "agent")
        for invalid in (None, {}, {"findings": None}, {"findings": [], "coverage": {}},
                        {"coverage": None}, {"coverage": {}, "thread_verdicts": {}}):
            with self.assertRaises(ValueError):
                mr_passes.report_fields(invalid)

    def test_markdown_only_review_omits_empty_code_assignment(self):
        for changes, expected in (
            ([("README.md", "README.md")], ["tests"]),
            ([("guide.md", "doc/guide.md")], ["tests"]),
            ([("guide.c", "doc/guide.md")], ["code", "tests"]),
        ):
            with self.subTest(changes=changes):
                roles = mr_passes.assignments(
                    "full_review", "standard", version(20), None, "repo",
                    thread_ids=[], changes=changes,
                )
                self.assertEqual(roles, expected)

    def test_covered_independent_skip_retains_role_and_reason(self):
        passes = dict(
            paths=["replica.c"],
            required=["code", "tests", "kernel"],
            results={
                "code": {"coverage": {"reviewed": ["replica.c"]}},
                "tests": {"coverage": {"reviewed": []}},
                "kernel": {
                    "coverage": {"reviewed": [], "skipped": {"replica.c": "no kernel tree"}}
                },
            },
        )
        expected = [dict(role="kernel", path="replica.c", reason="no kernel tree")]
        self.assertEqual(mr_passes.coverage_summary(passes)["covered_skips"], expected)
        body = MESSAGES.review_note(version(20), None, passes=passes, published=set(), threads={})
        self.assertNotIn("replica.c", body)
        self.assertNotIn("no kernel tree", body)
        self.assertIn("| Файлы | ✅ Code · ✅ Tests · ⚠️ Kernel "
                      "(пропущены файлы) |", body)
        self.assertEqual(mr_passes.completeness(passes), "partial")
        mr_passes.retry_files(passes)
        self.assertEqual(mr_passes.coverage_summary(passes)["covered_skips"], expected)

    def test_incomplete_assignments_cannot_supply_or_reuse_review_evidence(self):
        passes = dict(required=["code"], results={})
        with self.assertRaisesRegex(ValueError, "path inventory"):
            mr_passes.record(passes, "code", "a", findings=[])
        self.assertEqual(passes["results"], {})
        passes.update(paths=["file"], results={"code": dict(agent="a", findings=[])})
        with self.assertRaisesRegex(ValueError, "missing coverage"):
            mr_passes.require_results(dict(action="incremental_review", passes=passes))
        with self.assertRaisesRegex(ValueError, "assigned discussion IDs"):
            mr_passes.record(dict(required=["threads"], paths=[], results={}), "threads", "a",
                             findings=[], thread_verdicts={})

    def test_empty_findings_still_require_the_assigned_evidence(self):
        for role in ("code", "kernel", "tests", "threads"):
            plan = dict(required=[role], results={}, paths=["a", "b"], thread_ids=[])
            with (self.subTest(role=role),
                  self.assertRaisesRegex(ValueError, "coverage|thread_verdicts")):
                mr_passes.record(plan, role, role, findings=[])
            if role != "threads":
                plan["assigned_paths"] = {role: ["a", "b"]}
                with self.assertRaisesRegex(ValueError, "every path"):
                    mr_passes.record(plan, role, role, findings=[], coverage={"reviewed": ["a"]})
            self.assertFalse(plan["results"])

    def test_skipped_files_prevent_an_empty_review_until_covered(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        plan = self.monitor.review_passes(1, token, scope="kernel")
        for role in plan["required"]:
            coverage = dict(reviewed=[], skipped=dict.fromkeys(plan["assigned_paths"][role],
                                                              "unavailable"))
            saved = submit(self.monitor, 1, token, role=role, agent=role,
                           findings=[], coverage=coverage)
        snap = self.monitor.show(1, token)
        done = self.monitor.complete(1, 20, token, snap["threads_at"])
        for report in (saved, snap, done, self.monitor.show(1)):
            self.assertEqual(report["file_coverage"]["reviewed"], 0)
        body = item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Файлы | ⚠️ Code (пропущены файлы) · "
                      "⚠️ Tests (пропущены файлы) · ⚠️ Kernel (пропущены файлы) |", body)
        self.assertNotIn("Прерывания", body)
        self.assertNotIn("notes.md", body)
        self.assertNotIn("unavailable", body)

        item["version"] = version(21, head="amended")
        token = self.monitor.claim(1, 21)["token"]

        def diff(repo, base, head):
            return [(p, p) for p in plan["paths"]] if base == "a" else []

        with patch("ori.mr.review.passes.changed_files", side_effect=diff), patch(
            "ori.mr.review.passes.subprocess.check_output", return_value=b"same tree"
        ):
            with self.assertRaisesRegex(ValueError, "outstanding paths"):
                self.monitor.review_passes(1, token, scope="empty")
            repeat = self.monitor.review_passes(1, token, scope="standard")
            self.assertEqual(repeat["paths"], plan["paths"])
            submit_passes(self.monitor, token)
            self.monitor.complete(1, 21, token, self.monitor.show(1, token)["threads_at"])
            item["version"] = version(22, head="amended-again")
            token = self.monitor.claim(1, 22)["token"]
            clean = self.monitor.review_passes(1, token, scope="empty")
            self.assertEqual(clean["paths"], [])
            self.assertEqual(clean["required"], [])

    def test_full_review_reports_gaps_after_release(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        self.monitor.review_passes(1, token, scope="standard")
        for invalid in (
            {"reviewed": ["not-in-diff"]},
            {"reviewed": ["notes.md"], "skipped": {"notes.md": "unreadable"}},
        ):
            with self.assertRaisesRegex(ValueError, "conflicting or out-of-diff"):
                submit(self.monitor, 1, token, role="code", agent="e", findings=[],
                       coverage=invalid)
        submit(self.monitor, 1, token, role="code", agent="code", findings=[],
               coverage={"reviewed": ["replica.c"]})
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 20)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["file_coverage"], {
            "total": 2, "reviewed": 1, "unreviewed": {"notes.md": None},
        })
        submit(self.monitor, 1, token, role="tests", agent="tests", findings=[],
               coverage={"reviewed": [], "skipped": {"notes.md": "binary"}})
        result = self.monitor.complete(1, 20, token, snap["threads_at"])
        self.assertEqual(result["file_coverage"]["unreviewed"], {"notes.md": "binary"})
        self.assertEqual(self.monitor.show(1)["file_coverage"], result["file_coverage"])
        body = item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Файлы | ✅ Code · ⚠️ Tests (пропущены файлы) |", body)
        self.assertNotIn("Прерывания", body)
        self.assertNotIn("notes.md", body)
        self.assertNotIn("binary", body)

        # If equivalence cannot be proven, a new head owes the full file inventory.
        item["version"] = version(21, head="amended")
        token = self.monitor.claim(1, 21)["token"]

        def diff(repo, base, head):
            if (base, head) == ("b", "amended"):
                return []
            self.assertIn((base, head), [("a", "b"), ("a", "amended")])
            return [("replica.c", "replica.c"), ("notes.md", "notes.md")]

        with patch("ori.mr.review.passes.changed_files", side_effect=diff), patch(
            "ori.mr.review.passes.subprocess.check_output", return_value=b"same tree"
        ):
            with self.assertRaisesRegex(ValueError, "outstanding paths"):
                self.monitor.review_passes(1, token, scope="empty")
            plan = self.monitor.review_passes(1, token, scope="standard")
        self.assertEqual(plan["paths"], ["replica.c", "notes.md"])
        self.assertEqual(plan["ready_roles"], ["code", "tests"])
        submit(self.monitor, 1, token, role="code", agent="code", findings=[],
               coverage={"reviewed": ["replica.c"]})
        submit(self.monitor, 1, token, role="tests", agent="tests", findings=[],
               coverage={"reviewed": [], "skipped": {"notes.md": "binary"}})
        self.monitor.complete(1, 21, token, self.monitor.show(1, token)["threads_at"])
        body = item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Файлы | ✅ Code · ⚠️ Tests (пропущены файлы) |", body)
        self.assertNotIn("Прерывания", body)
        self.assertNotIn("notes.md", body)

        item["version"] = version(22, head="updated")
        token = self.monitor.claim(1, 22)["token"]

        def renamed(repo, base, head):
            if head == "amended":
                return diff(repo, base, head)
            if base == "amended":
                return [("notes.md", "guide.md")]
            return [("replica.c", "replica.c"), ("guide.md", "guide.md")]

        with patch("ori.mr.review.passes.changed_files", side_effect=renamed):
            plan = self.monitor.review_passes(1, token, scope="standard")
        self.assertEqual(plan["paths"], ["replica.c", "guide.md"])
        submit_passes(self.monitor, token)
        done = self.monitor.complete(1, 22, token, self.monitor.show(1, token)["threads_at"])
        self.assertEqual(done["file_coverage"]["unreviewed"], {})

    def test_update_reviews_unchanged_and_dropped_paths_but_excludes_target_only_changes(self):
        changes = {
            ("advanced", "new"): [("stable.c", "stable.c")],
            ("a", "b"): [("gone.c", "gone.c"), ("stable.c", "stable.c")],
            ("b", "new"): [("gone.c", "gone.c"), ("target.c", "target.c")],
        }

        def diff(repo, base, head):
            return changes[base, head]

        with patch("ori.mr.review.passes.changed_files", side_effect=diff):
            current = version(21, base="advanced", head="new")
            files = mr_passes.revision_changes(".", current, version(20))
        self.assertEqual(files, [("stable.c", "stable.c"), ("gone.c", "gone.c")])

    def test_draft_and_published_finding_share_the_same_format(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        finding = dict(
            priority="high",
            attribution="worsened",
            test=True,
            blocker=True,
            likelihood="low",
            body="Описание.",
            models=["model-1", "model-1"],
        )
        draft = MESSAGES.format_finding(finding)
        self.assertEqual(
            draft.splitlines(),
            [
                "**Блокер · Высокий приоритет · Серия усугубила существующую проблему"
                " · Ошибка в самом тесте · Низкая вероятность**",
                "",
                "Описание.",
                "",
                "— LLM Codex · `model-1`",
            ],
        )
        submit_passes(self.monitor, token, models=finding.pop("models"))
        publish(self.monitor, token, {"finding": finding})
        posted = item["discussions"][-1]["notes"][0]["body"]
        self.assertEqual(posted.rsplit("\n\n", 1)[0], draft)
        with self.assertRaisesRegex(ValueError, "structured"):
            publish(self.monitor, token, {"body": "unsigned"})
        for changes in (
            dict(priority="P1"),
            dict(attribution="new"),
            dict(test="false"),
            dict(blocker="true"),
            dict(likelihood="rare"),
            dict(likelihood=None),
            dict(models=["two words"]),
        ):
            with self.assertRaises(ValueError):
                MESSAGES.format_finding({**finding, **changes})

    def test_finding_likelihood_without_optional_labels(self):
        finding = {"priority": "low", "body": "text"}
        cases = (
            ({}, "Вероятность не оценена"),
            ({"likelihood": "unknown"}, "Вероятность не оценена"),
            ({"likelihood": "high"}, "Высокая вероятность"),
            ({"likelihood": "medium"}, "Средняя вероятность"),
        )
        for fields, label in cases:
            with self.subTest(fields=fields):
                self.assertEqual(
                    MESSAGES.format_finding({**finding, **fields}),
                    f"**Низкий приоритет · {label}**\n\ntext\n\n— LLM Codex",
                )

    def test_retry_saved_inline_intent_preserves_its_marker(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        draft = dict(body="signed body", position=dict(
            old_path="p", new_path="p", new_line=1, base="a", head="b"))
        with self.db:
            marker = self.monitor.findings.prepare(1, item["version"], item["version"], draft)
        with self.assertRaisesRegex(ValueError, "structured finding"):
            publish(self.monitor, token, draft)
        receipt = publish(self.monitor, token, {"retry": marker})
        self.assertIn(marker, item["discussions"][0]["notes"][0]["body"])
        self.assertEqual(publish(self.monitor, token, {"retry": marker}), receipt)
        self.assertEqual(len(item["discussions"]), 1)

    @patch("ori.mr.review.anchors.unique_line", return_value=4)
    def test_pinned_inline_and_owned_thread_writes(self, unique):
        item = self.api.add(
            1, discussions=[{"id": "manual", "status": "open", "notes": [note(3, 1)]}]
        )
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        for body in (None, "reply"):
            with self.assertRaisesRegex(ValueError, "registered"):
                self.monitor.update_thread(1, token, "manual", body)
        pos = {"old_path": "old.c", "new_path": "new.c", "old_line": 4}
        with self.assertRaisesRegex(ValueError, "quote anchor"):
            publish(
                self.monitor,
                token,
                {
                    "finding": {"priority": "medium", "body": "x"},
                    "position": {**pos, "head_sha": "other"},
                },
            )
        finding = {"priority": "medium", "body": "x"}
        with self.assertRaisesRegex(ValueError, "quote"):
            publish(self.monitor, token, {"finding": finding, "position": pos})
        inspected = self.monitor.show(1, token)["discussion_at"]
        listed = dict(gitlab_version(20), created_at="2026-01-01T00:00:00Z")
        self.api.get = Mock(side_effect=[[listed], {
            **gitlab_version(20),
            "diffs": [dict(old_path="old.c", new_path="new.c", diff="@@ -4 +4 @@\n-old\n+new\n")],
        }])
        mr = dict(iid=1, diff_refs=dict(base_sha="a", start_sha="s", head_sha="b"))
        refs, _ = self.api.diff_refs({}, mr)
        self.assertEqual(refs["created_at"], listed["created_at"])
        refreshed = self.api.pin_revision(1)
        pins = [dict(refreshed, diff=refs), refreshed]
        with patch.object(self.api, "pin_revision", side_effect=pins):
            receipt = transport(self.monitor, 1, token, inspected, {
                "finding": finding, "anchor": {"path": "old.c", "quote": "old", "side": "old"},
            })
        thread = item["discussions"][-1]
        self.assertEqual(
            thread["notes"][0]["position"],
            {
                **pos,
                "base_sha": "a",
                "start_sha": "s",
                "head_sha": "b",
                "position_type": "text",
            },
        )
        thread["status"] = "resolved"
        with self.assertRaisesRegex(ValueError, "open registered"):
            self.monitor.update_thread(1, token, receipt["discussion"], "reply")

    def test_diff_version_change_during_placement_blocks_publication(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        inspected = self.monitor.show(1, token)["discussion_at"]
        before = self.api.pin_revision(1)
        after = dict(before, diff=dict(before["diff"], id=21))
        with patch.object(self.api, "pin_revision", side_effect=[before, after]):
            with self.assertRaisesRegex(ValueError, "diff changed"):
                transport(self.monitor, 1, token, inspected, {
                    "finding": {"priority": "medium", "body": "Finding"},
                })
        self.assertFalse(item["discussions"])

    def test_reply_only_posts_to_the_inspected_discussion(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]
        old = self.monitor.show(1, token)["discussions"][0]["seen_at"]
        ours["notes"].append(note(2, 2, body="New context"))
        self.api.post = Mock(wraps=self.api.post)
        with self.assertRaisesRegex(ValueError, "discussion changed"):
            self.monitor.update_thread(1, token, "ours", "Old answer", seen_at=old)
        self.api.post.assert_not_called()
        current = self.monitor.show(1, token)["discussions"][0]["seen_at"]
        self.monitor.update_thread(1, token, "ours", "Updated answer", seen_at=current)
        self.api.post.assert_called_once()

    def test_reject_invalid_reply_text_and_model_before_posting(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]
        seen = self.monitor.show(1, token)["discussions"][0]["seen_at"]
        for body, model in (("  ", None), ("Reply\n\n— LLM Codex · `writer`", None),
                            ("Reply\n\n<!-- ori-mr-reply:x -->", None), ("Reply", "bad`id")):
            with self.subTest(body=body, model=model), self.assertRaises(ValueError):
                self.monitor.update_thread(1, token, "ours", body, model=model, seen_at=seen)
        self.assertEqual(len(ours["notes"]), 1)

    def test_reply_receipt_survives_resolution_after_a_lost_response(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]
        seen = self.monitor.show(1, token)["discussions"][0]["seen_at"]
        post = self.api.post

        def reply(body, model):
            return self.monitor.update_thread(1, token, "ours", body, model=model, seen_at=seen)

        def lose_response(path, data):
            post(path, data)
            raise TimeoutError

        with patch.object(self.api, "post", side_effect=lose_response):
            with self.assertRaises(TimeoutError):
                reply("answer\n", "writer")
        ours["status"] = "resolved"
        with patch.object(self.api, "post") as send:
            receipt = reply("answer", "writer")
            self.assertEqual(receipt, {"reply": ours["notes"][-1]["id"]})
            with self.assertRaisesRegex(ValueError, "open registered"):
                reply("answer", "other-model")
            with self.assertRaisesRegex(ValueError, "open registered"):
                reply("another answer", "writer")
            send.assert_not_called()

    def test_only_the_monitors_own_reply_carries_the_thread_pass_verdict(self):
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                api = FakeGitLab()
                with journal() as db:
                    monitor = ori_monitor(api, db)
                    thread = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
                    item = api.add(1, discussions=[thread])
                    register_thread(monitor, 1, "ours", 1)
                    token = monitor.claim(1, 20)["token"]
                    submit_passes(monitor, token)
                    monitor.complete(1, 20, token, monitor.show(1, token)["threads_at"])
                    item["version"] = version(21, head="amended")
                    token = monitor.claim(1, 21)["token"]
                    submit_passes(monitor, token)
                    seen = monitor.show(1, token)["discussions"][0]["seen_at"]
                    post = api.post

                    def lose_response(path, payload):
                        if concurrent:
                            thread["notes"].append(note(9, 2, body="New evidence"))
                        post(path, payload)
                        raise TimeoutError

                    with patch.object(api, "post", side_effect=lose_response):
                        with self.assertRaises(TimeoutError):
                            monitor.update_thread(1, token, "ours", "Retry still fails",
                                                  seen_at=seen)
                    monitor = ori_monitor(api, db)
                    monitor.update_thread(1, token, "ours", "Retry still fails", seen_at=seen)
                    snap = monitor.show(1, token)
                    current = snap["discussions"][0]
                    self.assertNotEqual(seen, current["seen_at"])
                    if concurrent:
                        self.assertIsNone(current["verdict"])
                        self.assertEqual(snap["recheck_threads"], ["ours"])
                    else:
                        self.assertEqual(current["verdict"]["status"], "unchanged")
                        self.assertEqual(current["verdict"]["seen_at"], current["seen_at"])
                        self.assertEqual(snap["recheck_threads"], [])
                        monitor.complete(1, 21, token, snap["threads_at"])

    def test_identical_replies_to_distinct_questions_have_distinct_receipts(self):
        thread = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]

        def reply(at):
            return self.monitor.update_thread(1, token, "ours", "Still reachable", seen_at=at)

        first = self.monitor.show(1, token)["discussions"][0]["seen_at"]
        sent = reply(first)
        thread["notes"].append(note(2, 2, body="Also with two replicas?"))
        current = self.monitor.show(1, token)["discussions"][0]["seen_at"]
        self.assertEqual(reply(first), sent)
        answer = reply(current)
        self.assertNotEqual(answer, sent)
        self.assertEqual(reply(current), answer)
        self.assertEqual(len(thread["notes"]), 4)

    def test_thread_write_renews_claim_and_rejects_retarget_without_a_show(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        item = self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        self.api.post = Mock(side_effect=lambda path, data: note(2, 1, **data))
        with patch("ori.mr.review.session.time.time", return_value=100) as now:
            token = self.monitor.claim(1, 20)["token"]
            seen = self.monitor.show(1, token)["discussions"][0]["seen_at"]
            now.return_value += CLAIM_SECONDS - 1
            self.monitor.update_thread(1, token, "ours", "First reply", seen_at=seen)
            now.return_value += 2
            self.monitor.update_thread(1, token, "ours", "Second reply", seen_at=seen)
            item["version"]["target_branch"] = "release"
            with self.assertRaisesRegex(ValueError, "version changed"):
                self.monitor.update_thread(1, token, "ours", "Obsolete reply", seen_at=seen)
        self.assertEqual(self.api.post.call_count, 2)

    def test_new_finding_reopened_without_a_reply_requires_a_verdict(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        tid = publish(self.monitor, token, {
            "finding": {"priority": "low", "body": "Finding"}})["discussion"]
        thread, = item["discussions"]
        self.assertEqual(self.monitor.show(1, token)["recheck_threads"], [])
        thread["status"] = "resolved"
        self.monitor.show(1)  # Another chat observed the closure during an active claim.
        self.monitor.release(1, token)
        thread["status"] = "open"
        resumed = ori_monitor(self.api, self.db)
        token = resumed.claim(1, 20)["token"]
        snap = resumed.show(1, token)
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], [tid])
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            resumed.complete(1, 20, token, snap["threads_at"])
        review_thread(resumed, token, tid, "same pinned code", "original trigger")
        resumed.complete(1, 20, token, snap["threads_at"])
        self.assertFalse(self.summary()["review_needed"])

    def test_reopening_journal_preserves_seen_at_and_verdict(self):
        self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        ids = [publish(self.monitor, token, {
            "finding": {"priority": "low", "body": body}})["discussion"]
            for body in ("first", "second")]
        first = self.monitor.show(1, token)["discussions"][0]
        verdict = dict(status="unchanged", evidence="trace at head", remaining="trigger")
        self.monitor.update_thread(1, token, ids[0], seen_at=first["seen_at"], verdict=verdict)
        snap = ori_monitor(self.api, self.db).show(1, token)
        self.assertEqual(snap["recheck_threads"], [])
        self.assertEqual(snap["discussions"][0]["seen_at"], first["seen_at"])
        self.assertEqual(snap["discussions"][0]["verdict"], verdict)

    def test_root_edit_before_first_show_requires_a_verdict(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        tid = publish(self.monitor, token, {
            "finding": {"priority": "low", "body": "Finding"}})["discussion"]
        item["discussions"][0]["notes"][0]["body"] += " edited"
        self.assertEqual(self.monitor.show(1, token)["recheck_threads"], [tid])

    def test_reply_to_new_finding_requires_a_verdict_before_completion(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        payload = {"finding": {"priority": "low", "body": "Finding"}}
        with patch.object(self.monitor.findings, "confirm", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publish(self.monitor, token, payload)
        [thread] = item["discussions"]
        tid = thread["id"]
        thread["notes"].append(note(101, 2, system=True))
        self.assertEqual(self.monitor.show(1, token)["recheck_threads"], [])
        thread["notes"].append(note(102, 2, body="Does the retry path still fail?"))
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 20)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], [tid])
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            self.monitor.complete(1, 20, token, snap["threads_at"])
        review_thread(self.monitor, token, tid, "trace at head", "retry still fails")
        self.monitor.complete(1, 20, token, snap["threads_at"])
        self.assertFalse(self.summary()["review_needed"])

    def test_new_revision_checks_replies_from_an_unfinished_version(self):
        item = self.api.add(1)
        first = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, first)
        tid = publish(self.monitor, first, {
            "finding": {"priority": "low", "body": "Finding on the first revision"},
        })["discussion"]
        self.monitor.release(1, first)
        item["version"] = version(21, head="amended")
        item["discussions"][0]["notes"].append(note(102, 2, body="Fixed in the new version?"))
        claim = self.monitor.claim(1, 21)
        self.assertEqual(claim["action"], "full_review")
        token = claim["token"]
        plan = self.monitor.review_passes(1, token, scope="standard")
        self.assertEqual(plan["thread_ids"], [tid])
        self.assertCountEqual(plan["ready_roles"], ["code", "tests", "threads"])
        snap = self.monitor.show(1, token)
        with self.assertRaisesRegex(ValueError, "missing reviewer results: code, tests, threads"):
            self.monitor.complete(1, 21, token, snap["threads_at"])
        submit_passes(self.monitor, token, reconcile=False)
        self.monitor.complete(1, 21, token, snap["threads_at"])
        self.assertFalse(self.summary()["review_needed"])

    def test_edit_before_publication_recovery_requires_current_verdict(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        payload = {"finding": {"priority": "low", "body": "Finding"}}
        with patch.object(self.monitor.findings, "confirm", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publish(self.monitor, token, payload)
        thread, = item["discussions"]
        root = thread["notes"][0]
        root["body"] = root["body"].replace("Finding", "Edited before recovery")
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["recheck_threads"], [thread["id"]])
        self.assertFalse(snap["pending_publications"])
        with self.assertRaisesRegex(ValueError, "recheck"):
            self.monitor.complete(1, 20, token, snap["threads_at"])
        reconcile_threads(self.monitor, token)
        self.monitor.complete(1, 20, token, snap["threads_at"])
        self.assertEqual([d["status"] for d in item["discussions"]], ["open"])

    @patch("ori.mr.review.anchors.unique_line", return_value=4)
    def test_interrupted_publication_recovers_ownership_before_completion(self, unique):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        payload = {
            "finding": {"priority": "medium", "body": "Finding"},
            "anchor": {"path": "app/file.c", "quote": "change"},
        }
        self.api.get = Mock(return_value={
            **gitlab_version(20), "diffs": [
                {"old_path": "app/file.c", "new_path": "app/file.c",
                 "diff": "@@ -3,0 +4 @@\n+change\n"}
            ],
        })
        with patch.object(self.monitor.findings, "confirm", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publish(self.monitor, token, payload)
        self.monitor.release(1, token)
        monitor = ori_monitor(self.api, self.db)
        token = monitor.claim(1, 20)["token"]
        inspected = monitor.show(1, token)
        self.assertTrue(inspected["discussions"][0]["agent_created"])
        receipt = publish(monitor, token, payload)
        self.assertEqual(len(item["discussions"]), 1)
        self.assertEqual(receipt["discussion"], item["discussions"][0]["id"])
        self.assertIsNone(
            monitor.complete(1, 20, token, inspected["threads_at"])["completion_note_id"]
        )
        self.assertEqual([d["status"] for d in item["discussions"]], ["open"])

    def test_unclaimed_show_recovers_observations_without_recording_a_review(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        payload = {"finding": {"priority": "low", "body": "Finding"}}
        with patch.object(self.monitor.findings, "confirm", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publish(self.monitor, token, payload)
        self.monitor.release(1, token)
        item["draft"] = True
        claim = self.db.execute("SELECT * FROM claims").fetchall()
        self.api.post = Mock()
        self.api.post_note = Mock()
        first = self.monitor.show(1)
        self.assertTrue(first["discussions"][0]["agent_created"])
        self.assertFalse(first["pending_publications"])
        item["discussions"][0]["notes"].append(note(101, 2, body="Reply"))
        self.assertNotEqual(first["threads_at"], self.monitor.show(1)["threads_at"])
        self.assertEqual(self.db.execute("SELECT * FROM claims").fetchall(), claim)
        self.assertIsNone(self.monitor.state.checkpoint(1))
        self.api.post.assert_not_called()
        self.api.post_note.assert_not_called()

    def test_unmatched_quote_posts_one_owned_general_thread(self):
        self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        self.api.get = Mock(return_value={**gitlab_version(20), "diffs": []})
        payload = {
            "finding": {"priority": "medium", "body": "Finding"},
            "anchor": {"path": "lost.c", "symbol": "read_block", "quote": "    finish();"},
        }
        receipt = publish(self.monitor, token, payload)
        self.assertEqual(publish(self.monitor, token, payload), receipt)
        [thread] = self.monitor.show(1)["discussions"]
        self.assertTrue(thread["agent_created"])
        self.assertNotIn("position", thread["notes"][0])
        self.assertIn("<code>lost.c</code> · <code>read_block</code>", thread["notes"][0]["body"])

    def test_unsent_intent_blocks_completion_until_withdrawn_or_retried(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        submit_passes(self.monitor, token)
        payload = {"finding": {"priority": "medium", "body": "Defect"}}
        with patch.object(self.api, "post", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                publish(self.monitor, token, payload)
        pending = self.monitor.show(1, token)["pending_publications"][0]
        item["discussions"].append(
            {"id": "human", "status": "open", "notes": [note(4, 2, body=pending["marker"])]}
        )
        inspected = self.monitor.show(1, token)
        self.assertFalse(inspected["discussions"][0]["agent_created"])
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            self.monitor.complete(1, 20, token, inspected["threads_at"])
        self.assertTrue(publication.discard(self.monitor, 1, token, pending["marker"])["discarded"])
        self.assertEqual(self.monitor.show(1, token)["pending_publications"], [])
        with self.assertRaisesRegex(ValueError, "unknown finding marker"):
            publish(self.monitor, token, {"retry": pending["marker"]})
        publish(self.monitor, token, payload)
        self.assertEqual(len(self.monitor.show(1, token)["outstanding_agent_threads"]), 1)

    def test_retarget_waits_for_the_owner_without_extending_its_lease(self):
        item = self.api.add(1)
        with patch("ori.mr.review.session.time.time", return_value=100) as now:
            token = self.monitor.start(1)["token"]
            item["version"]["target_branch"] = "release"
            now.return_value += CLAIM_SECONDS - 1
            with self.assertRaisesRegex(ValueError, "version changed"):
                self.monitor.show(1, token)
            self.assertEqual(self.monitor.start(1)["reason"], "in_progress")
            now.return_value += 1
            new = self.monitor.start(1)
            self.assertTrue(new["claimed"])
            self.assertEqual(new["version"]["target_branch"], "release")
            self.assertFalse(self.monitor.release(1, token)["released"])

    def test_claim_expiry_version_change_and_interruption(self):
        self.queue.scan()
        item = self.api.add(1)
        with patch("ori.mr.review.session.time.time", return_value=100) as now:
            old = self.monitor.claim(1, 20)["token"]
            now.return_value += CLAIM_SECONDS - 1
            self.monitor.show(1, old)
            now.return_value += 2
            self.assertEqual(self.monitor.show(1)["reason"], "in_progress")
            now.return_value += CLAIM_SECONDS
            self.assertTrue(self.monitor.show(1)["review_needed"])
            replacement = self.monitor.claim(1, 20)["token"]
            self.assertFalse(self.monitor.release(1, old)["released"])
            with self.assertRaises(ValueError):
                self.monitor.complete(1, 20, old)
            item["version"] = version(21, head="new")
            with self.assertRaises(ValueError):
                self.monitor.show(1, replacement)
            self.assertEqual(self.monitor.start(1)["reason"], "in_progress")
            self.assertTrue(self.monitor.release(1, replacement)["released"])
            current = self.monitor.claim(1, 21)["token"]
            self.assertEqual(self.monitor.claim(1, 21), {"claimed": False, "reason": "in_progress"})
            with self.assertRaises(ValueError):
                self.monitor.complete(1, 20, replacement)
            self.assertFalse(self.monitor.release(1, replacement)["released"])
            self.assertEqual(self.monitor.show(1, current)["version"]["head"], "new")
            self.assertTrue(self.monitor.release(1, current)["released"])
            self.assertTrue(self.queue.scan()["merge_requests"][0]["review_needed"])

    def finish(self, action="full_review"):
        version_id = self.api.items[1]["version"]["id"]
        claim = self.monitor.claim(1, version_id)
        self.assertEqual(claim["action"], action)
        token = claim["token"]
        inspected = self.monitor.show(1, token)
        submit_passes(self.monitor, token)
        return self.monitor.complete(1, version_id, token, inspected["threads_at"])

    def summary(self):
        return self.queue.scan(summary=True)["merge_requests"][0]

    def test_reopening_adds_threads_without_replacing_the_file_plan(self):
        thread = dict(id="old", status="resolved", notes=[note(1, 1)])
        item = self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "old", 1)
        self.finish()
        item["version"] = version(21, head="amended")
        token = self.monitor.start(1)["token"]
        plan = self.monitor.review_passes(1, token, scope="standard")
        self.assertEqual(plan["ready_roles"], ["code", "tests"])
        thread["status"] = "open"
        self.monitor.release(1, token)
        resumed = self.monitor.start(1)
        self.assertCountEqual(resumed["pending_roles"], ["code", "tests", "threads"])
        self.assertEqual(resumed["review_plan"]["passes"]["thread_ids"], ["old"])
        token = resumed["token"]
        for role in ("code", "tests"):
            submit(self.monitor, 1, token, role=role, agent=role, findings=[],
                   coverage={"reviewed": plan["assigned_paths"][role]})
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            self.monitor.complete(1, 21, token, resumed["threads_at"])

    def test_resume_incremental_review_with_only_the_threads_pass_pending(self):
        mr = self.api.add(1, discussions=[dict(id="open", status="open", notes=[note(1, 1)])])
        register_thread(self.monitor, 1, "open", 1)
        self.finish()
        mr["version"] = version(21, head="new")
        token = self.monitor.claim(1, 21)["token"]
        plan = self.monitor.review_passes(1, token, scope="standard")
        for role in ("code", "tests"):
            saved = submit(self.monitor, 1, token, role=role, agent=role, findings=[],
                           coverage={"reviewed": plan["assigned_paths"][role]})
        self.monitor.release(1, token)

        monitor = ori_monitor(self.api, self.db)
        claim = monitor.claim(1, 21)
        self.assertEqual(claim["action"], "incremental_review")
        token = claim["token"]
        plan = monitor.show(1, token)["review_plan"]["passes"]
        self.assertNotIn("results", saved)
        self.assertEqual(list(plan["results"]), saved["completed_roles"])
        self.assertEqual(set(plan["required"]) - plan["results"].keys(), {"threads"})
        seen = monitor.show(1, token)["discussions"][0]["seen_at"]
        submit(monitor, 1, token, role="threads", agent="threads-agent",
               findings=[], thread_verdicts={"open": dict(
                   status="unchanged", seen_at=seen, remaining="trigger",
                   evidence="still reachable")})
        monitor.complete(1, 21, token, monitor.show(1, token)["threads_at"])
        self.assertEqual(monitor.show(1)["reason"], "reviewed")

    def test_incremental_after_multiple_pushes_and_delayed_completion_note(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        item = self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        item["version"] = version(21, head="intermediate")
        abandoned = self.monitor.claim(1, 21)
        item["version"] = version(22, head="latest")
        self.assertEqual(self.summary()["reason"], "in_progress")
        self.assertFalse(self.monitor.claim(1, 22, again=True)["claimed"])
        self.monitor.release(1, abandoned["token"])
        self.assertEqual(self.summary()["action"], "incremental_review")
        claim = self.monitor.claim(1, 22)
        self.assertEqual(claim["previous_version"], version(20))
        token = claim["token"]
        threads = self.monitor.show(1, token)["threads_at"]
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.monitor.complete(1, 21, abandoned["token"], threads)
        self.assertEqual(self.monitor.show(1, token)["review_plan"]["reviewed_from"], "b")
        submit_passes(self.monitor, token)
        result = self.monitor.complete(1, 22, token, threads)
        self.assertIsNone(result["completion_note_id"])
        ours["status"] = "resolved"
        self.finish("follow_up")
        self.assertIn("`b` → `latest`", item["discussions"][-1]["notes"][0]["body"])
        item["version"] = version(23, head="another")
        self.assertEqual(self.monitor.claim(1, 23)["previous_version"], version(22, head="latest"))

    def test_full_repeat_refreshes_review_note_once_even_after_lost_reply(self):
        item = self.api.add(1)
        self.finish()
        item["version"] = version(21, head="v2")
        existing = self.finish("incremental_review")["completion_note_id"]
        row = item["discussions"][-1]["notes"][0]
        self.assertIn("`b` → `v2`", row["body"])
        token = self.monitor.claim(1, 21, again=True)["token"]
        submit_passes(self.monitor, token)
        inspected = self.monitor.show(1, token)["threads_at"]
        post = self.api.post

        def lost(*args, **kwargs):
            post(*args, **kwargs)
            raise TimeoutError("lost reply")

        with patch.object(self.api, "post", side_effect=lost), self.assertRaises(TimeoutError):
            self.monitor.complete(1, 21, token, inspected)
        self.monitor.release(1, token)
        self.assertEqual(self.summary()["reason"], "completion_pending")
        with patch.object(self.api, "post", side_effect=AssertionError):
            self.assertEqual(self.finish("follow_up")["completion_note_id"], existing)
        self.assertIn("| Основное ревью | 🟢 Завершено |", row["body"])
        self.assertEqual(len(item["discussions"]), 1)

    def test_explicit_full_repeat_and_promotion_record_full_coverage(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        item = self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        item["version"] = version(21, head="v2")
        self.finish("incremental_review")
        repeat = self.monitor.claim(1, 21, again=True)
        token = repeat["token"]
        ours["status"] = "resolved"
        submit_passes(self.monitor, token)
        self.monitor.complete(1, 21, token, self.monitor.show(1, token)["threads_at"])
        body = item["discussions"][-1]["notes"][0]["body"]
        self.assertIn("| Основное ревью | 🟢 Завершено |", body)
        item["version"] = version(22, head="v3")
        token = self.monitor.claim(1, 22)["token"]
        self.monitor.promote_full(1, token)
        snapshot = self.monitor.show(1, token)
        self.assertEqual(snapshot["review_plan"]["action"], "full_review")
        submit_passes(self.monitor, token)
        self.monitor.complete(1, 22, token, snapshot["threads_at"])
        self.assertIsNone(self.monitor.state.checkpoint(1)["reviewed_from"])

    def test_interrupted_repeat_and_promotion_keep_their_full_scope(self):
        item = self.api.add(1)
        self.finish()
        repeat = self.monitor.claim(1, 20, again=True)
        self.monitor.release(1, repeat["token"])
        self.assertEqual(self.summary()["action"], "full_review")
        self.finish()
        self.assertFalse(self.summary()["review_needed"])

        item["version"] = version(21, head="v2")
        claim = self.monitor.claim(1, 21)
        self.assertEqual(claim["action"], "incremental_review")
        self.monitor.promote_full(1, claim["token"])
        with patch("ori.mr.review.session.time.time", return_value=10**10):
            self.assertEqual(self.summary()["action"], "full_review")
            resumed = self.monitor.claim(1, 21)
            self.assertNotEqual(resumed["token"], claim["token"])
            self.assertEqual(resumed["action"], "full_review")
            self.assertFalse(self.monitor.release(1, claim["token"])["released"])
            self.monitor.release(1, resumed["token"])
        item["version"] = version(22, head="v3")
        self.assertEqual(self.summary()["action"], "incremental_review")

    def test_retarget_and_explicit_full_review(self):
        item = self.api.add(1)
        self.finish()
        item["version"] = version(21, head="new")
        item["version"]["target_branch"] = "release"
        self.assertEqual(self.summary()["action"], "full_review")
        item["version"]["target_branch"] = "develop"
        claim = self.monitor.claim(1, 21, again=True)
        self.assertEqual(claim["action"], "full_review")
        self.monitor.release(1, claim["token"])
        self.assertEqual(self.summary()["action"], "full_review")
        self.finish()
        item["version"] = version(22, head="next")
        self.assertEqual(self.summary()["action"], "incremental_review")

    def test_repeat_requires_an_earlier_review_and_preserves_known_targets(self):
        item = self.api.add(1)
        with self.assertRaisesRegex(ValueError, "earlier completed review"):
            self.monitor.claim(1, 20, repeat=True)
        self.queue.scan()
        item["version"] = version(21, head="new")
        with self.assertRaisesRegex(ValueError, "earlier completed review"):
            self.monitor.claim(1, 21, repeat=True)
        self.finish()
        with self.assertRaisesRegex(ValueError, "earlier completed review"):
            self.monitor.claim(1, 21, repeat=True)
        item["version"] = version(22, head="retargeted")
        item["version"]["target_branch"] = "release"
        with self.assertRaisesRegex(ValueError, "same target and source branches"):
            self.monitor.claim(1, 22, repeat=True)
        self.assertEqual(self.summary()["action"], "full_review")

    def test_reclaimed_follow_up_reuses_the_verdict_for_an_answered_thread(self):
        threads = [dict(id=tid, status="open", notes=[note(i, 1)])
                   for i, tid in enumerate(("a", "b"), 1)]
        self.api.add(1, discussions=threads)
        for thread in threads:
            register_thread(self.monitor, 1, thread["id"], thread["notes"][0]["id"])
        self.finish()
        for i, thread in enumerate(threads, 3):
            thread["notes"].append(note(i, 2, body="Please check the fix"))
        token = self.monitor.claim(1, 20)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], ["a", "b"])
        seen = snap["discussions"][0]["seen_at"]
        verdict = dict(status="fixed", evidence="guard at head", remaining=None)
        self.monitor.update_thread(1, token, "a", seen_at=seen, verdict=verdict)
        self.monitor.release(1, token)
        token = self.monitor.claim(1, 20)["token"]
        snap = self.monitor.show(1, token)
        self.assertEqual(snap["changed_agent_threads"], ["a", "b"])
        self.assertEqual(snap["review_plan"]["passes"]["thread_ids"], ["b"])
        self.assertEqual(snap["discussions"][0]["verdict"], verdict)

    def test_pending_diff_keeps_verdict_until_a_pinned_observation(self):
        thread = dict(id="ours", status="open", notes=[note(1, 1)])
        mr = self.api.add(1, discussions=[thread])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        before = self.monitor.show(1)["discussions"][0]
        self.assertEqual(before["verdict"]["status"], "unchanged")
        revision = mr["version"]
        mr["version"] = None
        self.assertEqual(self.monitor.show(1)["reason"], "diff_pending")
        self.assertEqual(self.queue.scan()["merge_requests"][0]["reason"], "diff_pending")
        mr["version"] = revision
        self.assertFalse(self.summary()["review_needed"])
        self.assertEqual(self.monitor.show(1)["discussions"][0], before)

        mr["version"] = None
        thread["notes"].append(note(2, 2, body="Does this apply to recovery?"))
        self.assertEqual(self.monitor.show(1)["reason"], "diff_pending")
        mr["version"] = revision
        changed = self.monitor.show(1)
        self.assertEqual(changed["action"], "follow_up")
        self.assertIsNone(changed["discussions"][0]["verdict"])

    def test_signed_root_affects_the_report_without_granting_write_access(self):
        signed = dict(id="external", status="open",
                      notes=[note(1, 1, body="Finding\n\n— LLM Codex · `model`")])
        item = self.api.add(1, discussions=[signed])
        self.assertEqual(self.finish()["outcome"], "findings")
        self.assertEqual(item["discussions"], [signed])
        self.assertFalse(self.monitor.show(1)["discussions"][0]["agent_created"])
        self.assertEqual(queue_view(self.monitor)["outcome"], "findings")
        signed["status"] = "resolved"
        self.assertEqual(self.finish("follow_up")["outcome"], "clean")
        report = item["discussions"][-1]
        report["status"] = "open"
        report["notes"].append(note(8, 2, body="Thanks"))
        self.assertEqual(queue_view(self.monitor)["outcome"], "clean")
        signed["status"] = "open"
        self.assertEqual(self.finish("follow_up")["outcome"], "findings")
        self.assertIn("⚪ Устарело", report["notes"][0]["body"])
        self.assertEqual(queue_view(self.monitor)["open"], 1)

    def test_follow_up_only_for_changes_in_registered_agent_threads(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        manual = {"id": "manual", "status": "open", "notes": [note(2, 1)]}
        item = self.api.add(1, discussions=[ours, manual])
        register_thread(self.monitor, 1, "ours", 1)
        self.assertIsNone(self.finish()["completion_note_id"])
        manual["notes"].append(note(3, 2))
        ours["notes"].append(note(4, 2, system=True))
        self.assertFalse(self.summary()["review_needed"])
        ours["notes"].append(note(5, 2))
        for _ in range(2):
            decision = self.summary()
            self.assertTrue(decision["review_needed"])
            self.assertEqual(decision["action"], "follow_up")
            self.assertEqual(decision["changed_agent_threads"], ["ours"])
            self.assertNotIn("discussions", decision)
        self.finish("follow_up")
        ours["notes"][-1]["body"] = "One more question"
        token = self.monitor.claim(1, 20)["token"]
        before = self.monitor.show(1, token)
        ours["notes"].append(note(6, 1, body="Reply from the same GitLab account"))
        with self.assertRaisesRegex(ValueError, "threads changed"):
            self.monitor.complete(1, 20, token, before["threads_at"])
        after = self.monitor.show(1, token)
        with self.assertRaisesRegex(ValueError, "missing reviewer results: threads"):
            self.monitor.complete(1, 20, token, after["threads_at"])
        # Issue against the latest reply, as the real coordinator does before dispatch.
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.monitor.state, "directory", Path(tmp)
        ):
            batch = tasks.prepare(self.monitor, 1, token, fixture("app"), {})
            self.assertEqual(batch["tasks"][0]["threads"],
                             {"ours": after["discussions"][0]["seen_at"]})
            submit_passes(self.monitor, token)
            self.monitor.complete(1, 20, token, after["threads_at"])
        self.assertFalse(self.summary()["review_needed"])
        ours["status"] = "resolved"
        self.assertEqual(self.summary()["action"], "follow_up")
        posted = self.finish("follow_up")["completion_note_id"]
        self.assertIsNotNone(posted)
        self.assertFalse(self.summary()["review_needed"])
        ours["status"] = "open"
        self.assertEqual(self.finish("follow_up")["outstanding_agent_threads"], ["ours"])
        ours["status"] = "resolved"
        self.assertNotEqual(self.finish("follow_up")["completion_note_id"], posted)
        self.assertEqual(len(item["discussions"]), 3)

    def test_observed_close_then_reopen_requires_follow_up_with_unchanged_text(self):
        ours = {"id": "ours", "status": "open", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        self.finish()
        before = self.monitor.show(1)
        ours["status"] = "resolved"
        self.monitor.show(1)
        ours["status"] = "open"
        after = self.monitor.show(1)
        self.assertNotEqual(before["threads_at"], after["threads_at"])
        self.assertEqual(after["changed_agent_threads"], ["ours"])
        self.finish("follow_up")
        self.assertFalse(self.summary()["review_needed"])

    def test_only_a_human_edit_invalidates_the_thread_receipt(self):
        quiet = {"id": "quiet", "status": "open", "notes": [note(1, 1)]}
        edited = {"id": "edited", "status": "open", "notes": [note(2, 1)]}
        self.api.add(1, discussions=[quiet, edited])
        for thread in (quiet, edited):
            register_thread(self.monitor, 1, thread["id"], thread["notes"][0]["id"])
        self.finish()
        quiet["notes"].append(note(3, 2, system=True))
        edited["notes"][0]["updated_at"] = "2026-12-11T12:00:00Z"
        for _ in range(2):
            self.assertEqual(self.summary()["changed_agent_threads"], ["edited"])
        self.finish("follow_up")
        self.assertFalse(self.summary()["review_needed"])

    def test_completion_follows_the_reviewed_version(self):
        item = self.api.add(1)
        self.queue.scan()
        self.assertFalse(self.summary()["review_needed"])
        first = self.finish()["completion_note_id"]
        self.assertFalse(self.summary()["review_needed"])
        item["version"] = version(21, base="c")
        self.assertEqual(self.summary()["action"], "incremental_review")
        claim = self.monitor.claim(1, 21)
        inspected = self.monitor.show(1, claim["token"])
        item["version"] = version(22, base="c", head="d")
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.monitor.complete(1, 21, claim["token"], inspected["threads_at"])
        self.assertEqual(len(item["discussions"]), 1)
        self.monitor.release(1, claim["token"])
        second = self.finish("incremental_review")["completion_note_id"]
        self.assertNotEqual(first, second)
        body = item["discussions"][-1]["notes"][0]["body"]
        self.assertIn(digest(item["version"]), body)
        self.assertFalse(self.summary()["review_needed"])

    def test_deleted_completion_note_only_needs_one_follow_up(self):
        item = self.api.add(1)
        first = self.finish()["completion_note_id"]
        checkpoint = self.monitor.state.checkpoint(1)
        removed = item["discussions"].pop()
        self.assertEqual(self.summary()["reason"], "completion_pending")
        # A quotation of the marker by a colleague is not our note.
        removed["notes"][0]["author"]["id"] = 2
        item["discussions"].append(removed)
        self.assertEqual(self.summary()["action"], "follow_up")
        new = self.finish("follow_up")["completion_note_id"]
        self.assertNotEqual(first, new)
        self.assertEqual(self.monitor.state.checkpoint(1)["passes"], checkpoint["passes"])
        self.assertFalse(self.summary()["review_needed"])
        self.assertEqual(len(item["discussions"]), 2)

    def test_completion_receipts_distinguish_targets_at_identical_diff_refs(self):
        item = self.api.add(1)
        first = self.finish()["completion_note_id"]
        item["version"]["target_branch"] = "release/stable"
        self.assertEqual(self.summary()["action"], "full_review")
        self.assertIsNone(self.monitor.show(1)["completion_note_id"])
        second = self.finish()["completion_note_id"]
        self.assertNotEqual(first, second)
        current, = item["discussions"]
        self.assertIn("release/stable", current["notes"][0]["body"])
        item["version"]["target_branch"] = "develop"
        self.assertNotIn(self.finish()["completion_note_id"], (None, first, second))
        current, = item["discussions"]
        self.assertIn("develop", current["notes"][0]["body"])

    def test_missing_registered_thread_is_not_a_resolution(self):
        item = self.api.add(1, discussions=[{"id": "d", "status": "open", "notes": [note(1, 1)]}])
        register_thread(self.monitor, 1, "d", 1)
        self.finish()
        discussion = item["discussions"].pop(0)
        result = self.finish("follow_up")
        self.assertIsNone(result["completion_note_id"])
        self.assertEqual(result["outstanding_agent_threads"], ["d"])
        self.assertEqual(result["status"], "INCOMPLETE")
        retry = self.summary()
        self.assertTrue(retry["review_needed"])
        self.assertEqual(retry["reason"], "missing_threads")
        self.assertEqual(retry["missing_agent_threads"], ["d"])
        self.assertEqual(self.finish("follow_up")["status"], "INCOMPLETE")
        item["version"] = version(21, head="v2")
        self.assertEqual(self.finish("incremental_review")["missing_agent_threads"], ["d"])
        self.assertEqual(self.summary()["action"], "follow_up")
        item["discussions"].append(discussion)
        self.finish("follow_up")
        item["discussions"].remove(discussion)
        self.assertEqual(self.finish("follow_up")["missing_agent_threads"], ["d"])
        discussion["status"] = "resolved"
        item["discussions"].append(discussion)
        self.assertIsNotNone(self.finish("follow_up")["completion_note_id"])

    def test_lost_post_response_is_reconciled_without_another_note(self):
        item = self.api.add(1)
        token = self.monitor.claim(1, 20)["token"]
        inspected = self.monitor.show(1, token)["threads_at"]
        post = self.api.post_note

        def lost(iid, body):
            post(iid, body)
            raise TimeoutError("lost response")

        submit_passes(self.monitor, token)
        with patch.object(self.api, "post_note", side_effect=lost):
            with self.assertRaises(TimeoutError):
                self.monitor.complete(1, 20, token, inspected)
        # A reply can turn a standalone note into a discussion before the retry.
        item["discussions"][0]["status"] = "open"
        item["discussions"][0]["notes"].append(note(101, 2))
        self.monitor.release(1, token)
        self.assertEqual(self.summary()["reason"], "completion_pending")
        self.assertEqual(self.finish("follow_up")["completion_note_id"], 100)
        self.assertFalse(self.summary()["review_needed"])
        self.assertEqual(len(item["discussions"]), 1)

    def test_change_during_final_refresh_leaves_work_pending(self):
        ours = {"id": "ours", "status": "resolved", "notes": [note(1, 1)]}
        self.api.add(1, discussions=[ours])
        register_thread(self.monitor, 1, "ours", 1)
        token = self.monitor.claim(1, 20)["token"]
        inspected = self.monitor.show(1, token)["threads_at"]
        original = self.api.review_snapshot(1)
        ours["status"] = "open"
        submit_passes(self.monitor, token)
        with patch.object(self.api, "review_snapshot",
                          side_effect=[original, self.api.review_snapshot(1)]):
            with self.assertRaisesRegex(ValueError, "changed before posting"):
                self.monitor.complete(1, 20, token, inspected)
        self.monitor.release(1, token)
        self.assertEqual(self.summary()["action"], "follow_up")
        self.assertIsNone(self.finish("follow_up")["completion_note_id"])
        self.assertFalse(self.summary()["review_needed"])
        ours["status"] = "resolved"
        self.assertIsNotNone(self.finish("follow_up")["completion_note_id"])


class GitLabTest(unittest.TestCase):
    @patch("ori.mr.forge.gitlab.subprocess.check_output")
    def test_posts_a_general_note_via_the_origin(self, cli):
        api = object.__new__(GitLab)
        api.repo, api.host, api.mrs = "/checkout", "lab:8443", "/projects/5/merge_requests"
        expected = note(17, 1, body="Проверено")
        cli.return_value = json.dumps(expected).encode()
        self.assertEqual(api.post_note(1, expected["body"]), expected)
        self.assertEqual(
            cli.call_args.args[0],
            [
                "glab",
                "api",
                "--method",
                "POST",
                "projects/5/merge_requests/1/notes",
                "--input",
                "-",
            ],
        )
        self.assertEqual(json.loads(cli.call_args.kwargs["input"]), {"body": expected["body"]})
        self.assertEqual(cli.call_args.kwargs["env"]["GITLAB_API_HOST"], "lab:8443")

    def test_discussion_writes_use_one_escaped_id_and_normalize_status(self):
        api = object.__new__(GitLab)
        api.mrs = "/projects/5/merge_requests"
        thread = {"id": "a/b", "notes": [note(4, 1, resolvable=True, resolved=True)]}
        api.post = Mock(side_effect=[note(5, 1, body="answer"), thread])
        path = "/projects/5/merge_requests/8/discussions/a%2Fb"
        api.reply(8, "a/b", "answer")
        api.post.assert_called_once_with(path + "/notes", {"body": "answer"})
        self.assertEqual(api.resolve(8, "a/b")["status"], "resolved")
        api.post.assert_called_with(path, {"resolved": True}, method="PUT")

    def test_origins(self):
        for url in (
            "git@lab:team/sub/app.git",
            "https://alice@lab/team/sub/app.git",
            "ssh://git@lab:22/team/sub/app.git",
        ):
            self.assertEqual(project_from_origin(url), ("lab", "team/sub/app"))
        self.assertEqual(
            project_from_origin("https://lab:8443/team/app"), ("lab:8443", "team/app")
        )
        with self.assertRaises(ValueError):
            project_from_origin("/tmp/local")

    @patch("ori.mr.forge.gitlab.subprocess.check_output")
    def test_reads_complete_paginated_discussions_from_origin_host(self, cli):
        api = object.__new__(GitLab)
        api.repo, api.host = "/checkout", "lab:8443"
        rows = [
            {"id": "a", "notes": [note(1, 3, body="Первая строка\nВторая строка")]},
            {"id": "b", "notes": [note(2, 4, position={"old_line": 8, "new_line": None})]},
        ]
        cli.return_value = b"\n".join(json.dumps(r, ensure_ascii=False).encode() for r in rows)
        self.assertEqual(api.get("/mrs/1/discussions", paginate=True), rows)
        args = cli.call_args.args[0]
        self.assertEqual(args[:4], ["glab", "api", "--method", "GET"])
        self.assertEqual(cli.call_args.kwargs["env"]["GITLAB_HOST"], "lab")
        self.assertEqual(cli.call_args.kwargs["env"]["GITLAB_API_HOST"], "lab:8443")
        self.assertIn("--paginate", args)
        self.assertEqual(args[args.index("--output") + 1], "ndjson")
        self.assertIn("mrs/1/discussions?per_page=100", args)
        self.assertEqual(cli.call_args.kwargs["cwd"], api.repo)

        cli.side_effect = subprocess.CalledProcessError(1, args, output=cli.return_value)
        with self.assertRaisesRegex(subprocess.SubprocessError, "exit status 1"):
            api.get("/mrs/1/discussions", paginate=True)
        cli.side_effect = None
        cli.return_value = b""
        self.assertEqual(api.get("/mrs/1/discussions", paginate=True), [])

    def test_retries_the_entire_read_and_discards_partial_pages(self):
        api = object.__new__(GitLab)
        api.repo, api.host = "/checkout", "lab"
        for cause in (b"glab: HTTP 502", b'ERROR\nGet "https://lab": EOF.',
                      b"read: connection reset by peer", b"glab: busy (HTTP 429)"):
            failed = subprocess.CalledProcessError(
                1, ["glab"], output=b'{"id":"partial"}\n', stderr=cause,
            )
            with (self.subTest(cause=cause), patch("ori.mr.forge.reads.time.sleep") as delay,
                  patch("ori.mr.forge.gitlab.subprocess.check_output",
                        side_effect=[failed, b'{"id":"complete"}\n']) as cli):
                rows = api.get("/mrs/1/discussions", paginate=True)
                self.assertEqual(rows, [{"id": "complete"}])
                first, second = cli.call_args_list
                self.assertEqual(first, second)
                self.assertEqual(first.kwargs["stderr"], subprocess.PIPE)
                delay.assert_called_once_with(1)

    def test_permanent_and_unknown_read_failures_stop_immediately(self):
        api = object.__new__(GitLab)
        api.repo, api.host = "/checkout", "lab"
        for cause, expected in (
            (b"glab: private (HTTP 403)", "HTTP 403 Forbidden"),
            (b"lookup private: no such host", "no such host"),
            (b"private", "exit status 1"),
        ):
            failed = subprocess.CalledProcessError(1, ["glab"], stderr=cause)
            with (self.subTest(cause=cause), patch("ori.mr.forge.reads.time.sleep") as delay,
                  patch("ori.mr.forge.gitlab.subprocess.check_output", side_effect=failed) as cli):
                with self.assertRaises(subprocess.SubprocessError) as error:
                    api.get("/mrs", source_branch="private")
                self.assertEqual(str(error.exception), f"glab mrs: {expected}")
                cli.assert_called_once()
                delay.assert_not_called()

    def test_write_failures_never_replay_comments_or_resolutions(self):
        api = object.__new__(GitLab)
        api.repo, api.host, api.mrs = "/checkout", "lab", "/mrs"
        failed = subprocess.CalledProcessError(1, ["glab"], stderr=b"glab: HTTP 503")
        with patch("ori.mr.forge.gitlab.subprocess.check_output", side_effect=failed) as cli:
            with self.assertRaises(subprocess.CalledProcessError):
                api.post_note(1, "comment")
            cli.assert_called_once()
            cli.reset_mock()
            with self.assertRaises(subprocess.CalledProcessError):
                api.resolve(1, "thread")
            cli.assert_called_once()

    def test_reports_preparing_diff_without_mixing_refs(self):
        api = object.__new__(GitLab)
        api.mrs = "/projects/5/merge_requests"
        api.host, api.project_id = "host", 10
        mr = dict(
            iid=1,
            source_project_id=10,
            target_project_id=10,
            title="MR",
            web_url="url",
            author={"id": 3},
            state="opened",
            draft=False,
            source_branch="topic",
            target_branch="main",
            sha="b",
            diff_refs={"base_sha": "a", "head_sha": "b", "start_sha": "s"},
        )
        api.branch_tip = Mock(return_value="s")
        api.get = Mock(side_effect=[mr, [gitlab_version(1)]] * 2)
        first = api.pin_revision(1)
        self.assertEqual(first["diff"], dict(id=1, base="a", start="s", head="b"))
        self.assertEqual(first["version"]["target_branch"], "main")
        self.assertIsNone(first["description"])
        self.assertIsNone(first["ci"])
        api.get.assert_called_with("/projects/5/merge_requests/1/versions", per_page=1)
        mr["sha"] = "new-source-tip"
        self.assertIsNone(api.pin_revision(1)["version"])

        mr.update(
            sha="b",
            description="Retry local I/O only.\n\nSee #13.",
            labels=["recovery"],
            milestone={"title": "alpha"},
            head_pipeline={"sha": "older", "status": "success", "web_url": "pipeline-url", "id": 8},
        )
        api.get = Mock(side_effect=[mr, [gitlab_version(1)], [], mr, [gitlab_version(1)]])
        item = api.review_snapshot(1)
        self.assertEqual(item["description"], mr["description"])
        self.assertEqual(item["labels"], ["recovery"])
        self.assertEqual(item["milestone"], "alpha")
        self.assertEqual(
            item["ci"], dict(commit="older", state="passed", url="pipeline-url", current=False)
        )
        self.assertEqual(item["version"]["head"], "b")

    def test_pins_both_projects_and_only_credits_ci_on_the_current_head(self):
        api = object.__new__(GitLab)
        api.host, api.project_id, api.mrs = "host", 10, "/projects/10/merge_requests"
        mr = dict(
            iid=1, title="MR", web_url="url", author=dict(id=2), draft=False, state="opened",
            source_project_id=42, target_project_id=10, source_branch="topic",
            target_branch="main", sha="b",
            diff_refs=dict(base_sha="a", start_sha="s", head_sha="b"),
            head_pipeline=dict(sha="b", status="success", web_url="pipeline"),
        )
        api.branch_tip = Mock(return_value="s")
        api.get = Mock(side_effect=[mr, [gitlab_version(5)], mr, mr])
        item = api.pin_revision(1)
        self.assertEqual(item["version"]["source_repository"], "gitlab/host/42")
        self.assertEqual(item["version"]["target_repository"], "gitlab/host/10")
        self.assertEqual(item["ci"], dict(commit="b", state="passed",
                                          url="pipeline", current=True))
        mr["source_project_id"] = None
        pending = api.pin_revision(1)
        self.assertIsNone(pending["version"])
        self.assertFalse(pending["ci"]["current"])
        mr["target_project_id"] = 42
        with self.assertRaisesRegex(ValueError, "selected repository"):
            api.pin_revision(1)

    def test_keeps_resolution_reply_and_location(self):
        root = note(11, 3, resolvable=True, resolved=True, position={"new_line": 8})
        reply = note(12, 4, body="Deferred to a separate change")
        result = discussion_item({"id": "d", "notes": [root, reply]})
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["notes"][0]["position"], {"new_line": 8})
        self.assertEqual(result["notes"][1], reply)
        self.assertNotIn("resolvable", result["notes"][0])
        root["resolved"] = False
        self.assertEqual(discussion_item({"id": "d", "notes": [root]})["status"], "open")
        self.assertEqual(discussion_item({"id": "c", "notes": [reply]})["status"], "comment")


if __name__ == "__main__":
    unittest.main()
