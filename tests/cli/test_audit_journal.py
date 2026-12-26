"""Persistence and independent observations without a Git checkout."""

import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

from ori.audit import records
from ori.common.git import CheckError
from ori.journal import store as journal


class Journal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plan = dict(
            id="one",
            base="a",
            repository="app",
            kind="audit",
            request="Review the implementation",
            scope=["file"],
            models={n: dict(model=n, effort="high") for n in ("kimi", "native")},
        )
        self.item = dict(path="file", title="Simplify setup", description="See file:9")
        self.data = [self.item]

    def record(self, name="native", **kw):
        return records.record(self.root, self.plan, 1, name, "answer", self.data, **kw)

    def test_keep_independent_evidence(self):
        self.assertFalse((self.root / journal.DB).exists())
        self.record(finished=1)
        self.record(finished=2)
        self.record("kimi", finished=3)
        (brief,) = journal.findings(self.root, brief=True)
        self.assertEqual(brief, dict(id="F-0001", path="file", title="Simplify setup"))
        self.assertEqual(len(journal.findings(self.root)[0]["notes"]), 2)

    def test_duplicate_matching_preserves_original_markdown_and_indentation(self):
        self.item.update(title="  Original\t", description="Example\r\n    code\r\n \n")
        self.record()
        self.data = [dict(self.item, title="Original", description="Example\n    code")]
        self.record("kimi")
        (found,) = journal.findings(self.root)
        self.assertEqual(found["title"], self.item["title"])
        self.assertEqual(found["description"], self.item["description"])
        self.assertEqual(len(found["notes"]), 2)
        self.plan["id"] = "two"
        self.data[0]["description"] = "Example\ncode"
        self.record()
        self.assertEqual(len(journal.findings(self.root)), 2)

    def test_sql_preserves_the_original_finding(self):
        self.record()
        with journal.connect(self.root, write=True) as db:
            for name in ("origin", "project", "path", "title", "description"):
                with (
                    self.subTest(field=name),
                    self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"),
                ):
                    db.execute(f"UPDATE findings SET {name}='changed' WHERE id=1")

    def test_project_owns_findings_through_triage_and_reopen(self):
        project = "demo"
        self.plan.update(repository=project)
        self.record()
        self.plan.update(id="two")
        self.record()
        item, = journal.findings(self.root, project="demo")
        self.assertEqual((item["id"], item["project"]),
                         ("F-0001", "demo"))
        self.assertEqual(len(item["notes"]), 2)
        self.assertEqual(records.results(self.root, "one")[0]["id"], item["id"])
        self.plan.update(id="three", kind="triage", versions={"F-0001": 2})
        self.data = [dict(id="F-0001", assessment="accepted", priority="normal", reason="verified")]
        self.record()
        self.plan.update(id="four", kind="fix", versions={"F-0001": 3})
        self.data = {"F-0001": "resolved"}
        self.assertEqual(self.record(), {"F-0001": "close"})
        journal.reopen(self.root, "F-0001", project="demo")
        with journal.connect(self.root) as db:
            row = db.execute("SELECT project, closed_by FROM findings").fetchone()
            self.assertEqual(tuple(row), (project, None))

    def test_select_reads_evidence_only_for_the_requested_details(self):
        long_title = "Full journal title " * 10
        self.item["title"] = long_title
        self.data.extend(
            dict(self.item, path=path) for path in ("src/a", "src/b", "other")
        )
        self.record()
        self.record("kimi")
        statements = []
        with (
            journal.connect(self.root) as db,
            patch.object(journal, "connect", return_value=nullcontext(db)),
        ):
            db.set_trace_callback(statements.append)
            rows = journal.select(self.root, [], titles_only=True, assessment="pending")
            self.assertEqual(len(rows), 4)
            self.assertEqual(
                rows[0],
                dict(
                    id="F-0001",
                    project="app",
                    path="file",
                    title=long_title,
                    assessment="pending",
                    source="audit",
                ),
            )
            self.assertEqual(sum("SELECT" in sql for sql in statements), 1)
            self.assertNotIn("description", " ".join(statements))
            statements.clear()
            with patch.object(journal, "provenance", wraps=journal.provenance) as provenance:
                details = journal.select(
                    self.root, ["F-0003", "src/", "F-2"], assessment="all"
                )
            self.assertEqual([x["path"] for x in details], ["src/b", "src/a"])
            self.assertEqual(provenance.call_count, 6)  # Two origins and two notes per finding.
            self.assertEqual(
                sum("JOIN sources ON sources.id=notes.receipt" in sql for sql in statements), 1
            )
            for item in details:
                self.assertEqual([n["executor"] for n in item["notes"]], ["native", "kimi"])

    def test_page_expands_only_visible_rows_and_keeps_selector_order(self):
        self.data = [dict(self.item, title=f"entry {i}") for i in range(12)]
        self.record()
        with patch.object(journal, "summary", wraps=journal.summary) as title:
            total, rows = journal.select(
                self.root, [], project="app", run="one", assessment="pending", window=(5, 3)
            )
            self.assertEqual((total, title.call_count), (12, 3))
            self.assertEqual([row["id"] for row in rows], ["F-0006", "F-0007", "F-0008"])
        self.assertEqual(journal.select(self.root, [], window=(0, 3)), (0, []))
        total, rows = journal.select(
            self.root, ["F-3", "F-1", "F-2"], assessment="all", window=(1, 1)
        )
        self.assertEqual((total, rows[0]["id"]), (3, "F-0001"))

    def test_sql_restricts_rows_before_materializing_summaries(self):
        self.data = [dict(self.item, path=p) for p in ("src_%/a", "src_%/b", "srcXx/c", "src_%x")]
        self.record()
        self.plan.update(id="other", repository="demo")
        self.record()
        review = dict(
            self.plan, id="review", kind="triage", repository="app", versions={"F-0001": 1}
        )
        decision = dict(id="F-0001", assessment="accepted", priority="normal", reason="confirmed")
        records.record(self.root, review, 1, "native", "review", [decision])
        for selectors, filters, expected in (
            (["F-3", "F-2", "F-3"], {"assessment": "all"}, ["F-0003", "F-0002"]),
            (["src_%/"], {"project": "app", "assessment": "pending"}, ["F-0002"]),
            ([], {"run": "one"}, ["F-0001"]),
            ([], {"project": "demo", "assessment": "all"}, [journal.code(i) for i in range(5, 9)]),
        ):
            with self.subTest(selectors=selectors, filters=filters), patch.object(
                journal, "summary", wraps=journal.summary
            ) as titles:
                rows = journal.select(self.root, selectors, titles_only=True, **filters)
                self.assertEqual([row["id"] for row in rows], expected)
                self.assertEqual(titles.call_count, len(expected))
        self.assertEqual(journal.select(self.root, ["F-2"], run="one"), [])
        with self.assertRaisesRegex(CheckError, "no matching findings"):
            journal.select(self.root, ["F-2"], run="other")

    def test_stale_base_cannot_close(self):
        self.record(finished=1)
        self.plan.update(id="two", kind="fix", base="b")
        self.data = {"F-0001": "fixed at file:9"}
        self.assertEqual(self.record("kimi", current=False), {"F-0001": "base-changed"})
        self.assertTrue(journal.findings(self.root))
        self.plan.update(id="three", base="c", versions={"F-0001": 1})
        self.record("kimi")
        self.assertEqual(journal.findings(self.root), [])
        (closed,) = journal.findings(self.root, closed=True)
        self.assertEqual((closed["base"], closed["reason"]), ("a", "fixed at file:9"))
        journal.reopen(self.root, "F-0001")
        self.assertTrue(journal.findings(self.root))

    def test_validate_a_single_finding(self):
        journal.validate_finding(self.item, ["file"])
        for bad in [
            dict(path="missing"),
            dict(title="two\nlines"),
            dict(description=" "),
            dict(id="F-0001"),
        ]:
            with self.assertRaises(CheckError):
                journal.validate_finding({**self.item, **bad}, ["file"])

    def test_unversioned_repair_cannot_close_a_finding(self):
        self.record()
        self.plan.update(id="older", kind="fix")
        self.data = {"F-0001": "older result"}
        self.assertEqual(self.record(), {"F-0001": "finding-changed"})
        self.assertEqual(records.results(self.root, "older"), [])
        self.assertTrue(journal.findings(self.root))

    def test_reopening_after_a_whitespace_only_match_keeps_a_single_open_id(self):
        self.record()
        repair = dict(self.plan, kind="fix", id="repair", versions={"F-0001": 1})
        data = {"F-0001": "obsolete"}
        records.record(self.root, repair, 1, "kimi", "answer", data)
        self.plan["id"] = "two"
        self.item["description"] += "\n"
        self.record()
        result = journal.reopen(self.root, "F-0001")
        self.assertEqual(result["id"], "F-0002")
        self.assertTrue(result["already_open"])
        self.assertEqual(len(journal.findings(self.root)), 1)

    def test_replaying_closure_after_manual_reopen_never_closes_again(self):
        self.record()
        self.plan.update(kind="fix", id="repair", versions={"F-0001": 1})
        self.data = {"F-0001": "obsolete"}
        outcome = self.record("kimi")
        self.assertEqual(outcome, {"F-0001": "close"})
        journal.reopen(self.root, "F-0001")
        self.assertEqual(self.record("kimi"), outcome)
        (item,) = journal.findings(self.root)
        self.assertEqual([n["action"] for n in item["notes"]], ["found", "close", "reopen"])

    def test_replaying_checkpoint_after_closure_does_not_reopen_or_duplicate(self):
        self.record("kimi")
        self.record(partial=True)
        repair = dict(self.plan, kind="fix", id="repair", versions={"F-0001": 2})
        data = {"F-0001": "obsolete"}
        records.record(self.root, repair, 1, "kimi", "answer", data)
        self.record()
        self.assertFalse(journal.findings(self.root))
        (closed,) = journal.findings(self.root, closed=True)
        self.assertEqual(len(closed["notes"]), 3)

    def test_equal_titles_do_not_merge_different_observations(self):
        self.record()
        self.item["description"] = "A different simplification at file:19"
        self.record("kimi")
        self.assertEqual(len(journal.findings(self.root)), 2)

    def test_foreign_schema_is_never_rewritten(self):
        path = self.root / journal.DB
        with closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE unrelated (id INTEGER); PRAGMA user_version = 3")
        before = path.read_bytes()
        for write in (False, True):
            with self.assertRaisesRegex(CheckError, "unsupported journal schema"):
                with journal.connect(self.root, write=write):
                    self.fail("unexpected database access")
        self.assertEqual(path.read_bytes(), before)

    def test_accepted_findings_require_a_priority_in_storage(self):
        self.record()
        self.plan.update(id="review", kind="triage", versions={"F-0001": 1}, group=1)
        self.data = [dict(id="F-0001", assessment="accepted", priority="normal", reason="verified")]
        self.record()
        with journal.connect(self.root, write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE notes SET priority=NULL WHERE action='accepted'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE notes SET priority='low' WHERE action='found'")
        self.assertEqual(records.assessed(self.root, self.plan, False)["priorities"],
                         dict(high=0, normal=1, low=0))
