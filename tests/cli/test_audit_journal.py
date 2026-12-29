"""Project journal transactions without a Git checkout."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from unittest.mock import patch

from ori.audit import records
from ori.common.git import CheckError
from ori.journal import database, query, store


class Journal(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.plan = dict(
            id="one", base="a", repository="app", kind="audit", request="Review setup",
            scope=["file"], models={n: dict(model=n, effort="high") for n in ("kimi", "native")},
        )
        self.item = dict(path="file", title="Simplify setup", description="See file:9")
        self.data = [self.item]

    def record(self, name="native", **options):
        data = [dict(item, checkpoint=str(i)) for i, item in enumerate(self.data)]
        records.record(self.plan, 1, name, "answer", data, **options)

    def confirm(self, *ids):
        with database.connect("app", write=True) as db:
            for identity in ids:
                store.assess(db, identity, "confirmed", "Verified", priority="normal")

    def repair(self, versions, *, current=True, run="repair"):
        plan = dict(self.plan, kind="fix", id=run, versions=versions)
        return records.record(plan, 1, "kimi", "answer", {"F-1": "resolved"}, current=current)

    def test_keep_independent_evidence(self):
        self.assertFalse(database.path("app").exists())
        self.record(finished=1)
        self.record(finished=2)
        self.record("kimi", finished=3)
        self.assertEqual(query.select([], project="app"), [])
        self.assertEqual([x["id"] for x in query.index("app")], ["O-1", "O-2"])
        self.confirm("O-1", "O-2")
        issue, = query.select([], project="app")
        self.assertEqual([o["executor"] for o in issue["observations"]], ["native", "kimi"])
        self.assertEqual([e["action"] for e in issue["history"]], ["create", "link"])

    def test_duplicate_matching_preserves_original_markdown_and_indentation(self):
        self.item.update(title="  Original\t", description="Example\r\n    code\r\n \n")
        self.record()
        self.data = [dict(self.item, title="Original", description="Example\n    code")]
        self.record("kimi")
        self.confirm("O-1", "O-2")
        found, = query.select([], project="app")
        self.assertEqual(found["title"], self.item["title"])
        self.assertEqual(found["description"], self.item["description"])
        self.assertEqual(len(found["observations"]), 2)
        self.plan["id"] = "two"
        self.data[0]["description"] = "Example\ncode"
        self.record()
        self.confirm("O-3")
        self.assertEqual(len(query.select([], project="app")), 2)

    def test_sql_preserves_the_original_and_decisions(self):
        self.record()
        self.confirm("O-1")
        with database.connect("app", write=True) as db:
            for table in ("observations", "assessments", "finding_history"):
                for statement in (f"UPDATE {table} SET id=2", f"DELETE FROM {table}"):
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                        db.execute(statement)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE findings SET priority=NULL")

    def test_project_owns_findings_through_triage_and_reopen(self):
        self.record()
        self.plan.update(id="two")
        self.record()
        plan = dict(self.plan, id="three", kind="triage", finding_versions={},
                    versions={"O-1": 0, "O-2": 0}, group=1)
        data = [dict(id=k, assessment="confirmed", priority="normal", reason="verified")
                for k in plan["versions"]]
        records.record(plan, 1, "native", "result", data)
        counts = records.assessed(plan, False)
        self.assertEqual(counts["priorities"], dict(high=0, normal=2, low=0))
        item, = query.select([], project="app", run="two")
        self.assertEqual(item["id"], "F-1")
        self.assertEqual(self.repair({"F-1": item["version"]}), {"F-1": "close"})
        with database.connect("app", write=True) as db:
            store.transition(db, "F-1", "reopen", "still current")
        self.assertEqual(query.select([], project="app", run="one")[0]["status"], "open")

    def test_page_expands_only_visible_rows_and_keeps_selector_order(self):
        self.data = [dict(self.item, title=f"entry {i}") for i in range(12)]
        self.record()
        statements = []
        with (
            database.connect("app") as db,
            patch.object(database, "connect", return_value=nullcontext(db)),
        ):
            db.set_trace_callback(statements.append)
            total, rows = query.select([], project="app", run="one", titles_only=True,
                                       assessment="pending", window=(5, 3))
            self.assertEqual(total, 12)
            self.assertEqual([row["id"] for row in rows], ["O-6", "O-7", "O-8"])
            self.assertIn("LIMIT 3 OFFSET 5", statements[-1])
            self.assertNotIn("description", " ".join(statements))
        self.assertEqual(query.select([], project="app", window=(0, 3)), (0, []))
        total, rows = query.select(["O-3", "O-1", "O-2"], project="app", window=(1, 1))
        self.assertEqual((total, rows[0]["id"]), (3, "O-1"))

    def test_sql_restricts_rows_by_path_run_and_decision(self):
        self.data = [dict(self.item, path=p) for p in ("src_%/a", "src_%/b", "srcXx/c", "src_%x")]
        self.record()
        self.plan.update(id="other", repository="demo")
        self.record()
        self.confirm("O-1")
        for selectors, filters, expected in (
            (["O-3", "O-2", "O-3"], {}, ["O-3", "O-2"]),
            (["src_%/"], {"assessment": "pending"}, ["O-2"]),
            ([], {"run": "one"}, ["F-1"]),
        ):
            rows = query.select(selectors, project="app", titles_only=True, **filters)
            self.assertEqual([row["id"] for row in rows], expected)
        self.assertEqual(query.select(["O-1"], project="app", assessment="pending"), [])
        with self.assertRaisesRegex(CheckError, "unknown audit"):
            query.select(["O-2"], project="app", run="other")

    def test_stale_base_or_missing_version_cannot_close(self):
        self.record()
        self.confirm("O-1")
        self.assertEqual(self.repair({}, current=False), {"F-1": "base-changed"})
        self.assertEqual(self.repair({}, run="next"), {"F-1": "finding-changed"})
        self.assertEqual(len(query.select([], project="app")), 1)
        self.repair({"F-1": 1}, run="latest")
        self.assertEqual(query.select([], project="app"), [])
        closed, = query.select([], project="app", closed=True)
        self.assertEqual((closed["base"], closed["reason"]), ("a", "resolved"))

    def test_validate_a_single_observation(self):
        store.validate_observation(self.item, ["file"])
        for bad in [dict(path="missing"), dict(title="two\nlines"), dict(description=" "),
                    dict(id="O-1"), dict(evidence=[])]:
            with self.assertRaises(CheckError):
                store.validate_observation({**self.item, **bad}, ["file"])

    def test_reopening_after_a_whitespace_only_match_keeps_a_single_open_id(self):
        self.record()
        self.confirm("O-1")
        self.repair({"F-1": 1})
        self.plan["id"] = "two"
        self.item["description"] += "\n"
        self.record()
        self.confirm("O-2")
        with database.connect("app", write=True) as db, self.assertRaisesRegex(
            CheckError, "already open"
        ):
            store.transition(db, "F-1", "reopen", "again")
        self.assertEqual(len(query.select([], project="app")), 1)

    def test_replaying_closure_after_manual_reopen_never_closes_again(self):
        self.record()
        self.confirm("O-1")
        self.assertEqual(self.repair({"F-1": 1}), {"F-1": "close"})
        with database.connect("app", write=True) as db:
            store.transition(db, "F-1", "reopen", "again")
        self.assertEqual(self.repair({"F-1": 1}), {"F-1": "close"})
        item, = query.select([], project="app")
        self.assertEqual([n["action"] for n in item["history"]], ["create", "close", "reopen"])

    def test_replaying_checkpoint_after_closure_does_not_reopen_or_duplicate(self):
        self.record(partial=True)
        self.confirm("O-1")
        self.repair({"F-1": 1})
        self.record()
        self.assertFalse(query.select([], project="app"))
        closed, = query.select([], project="app", closed=True)
        self.assertEqual(len(closed["observations"]), 1)
        self.assertEqual(query.index("app"), [])

    def test_foreign_schema_is_never_rewritten(self):
        path = database.path("app")
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE unrelated (id INTEGER); PRAGMA user_version = 3")
        before = path.read_bytes()
        for write in (False, True):
            with self.assertRaisesRegex(CheckError, "unsupported journal schema"):
                with database.connect("app", write=write):
                    self.fail("unexpected database access")
        self.assertEqual(path.read_bytes(), before)
