"""Project journal transactions without a Git checkout."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from unittest.mock import patch

from ori.common.git import CheckError
from ori.investigation import records, triage
from ori.journal import database, query, repair, store


class Journal(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.plan = dict(
            id="one", base="a", repository="app", kind="audit", request="Review setup",
            scope=["file"], context={}, started=1,
            assignments={f"A-{i}": dict(executor=n, model=n, effort="high", timeout=None,
                                       role="auditor")
                         for i, n in enumerate(("native", "kimi"), 1)},
        )
        self.item = dict(path="file", title="Simplify setup", description="See file:9")
        self.data = [self.item]

    def receipt(self, plan, slot, data, *, partial=False, current=True):
        roles = {"audit": "auditor", "triage": "assessor", "fix": "repair"}
        settings = dict(plan["assignments"][slot], role=roles[plan["kind"]])
        plan = dict(plan, assignments={slot: settings})
        task = records.assignment(plan, slot, 1)
        status = "paused" if partial else "completed"
        key = task.id + "-partial" if partial else task.id
        history = [dict(id=key, started=1, status=status)]
        if getattr(self, "partial", None) == task.id and not partial:
            history.insert(0, dict(id=task.id + "-partial", started=1, status="paused"))
        if partial:
            self.partial = task.id
        task.sync(dict(status=status, history=history))
        if plan["kind"] == "audit":
            data = [dict(item, attempt=key) for item in data]
        return records.record(plan, 1, slot, data, partial=partial, current=current)

    def record(self, slot="A-1", **options):
        data = [dict(item, checkpoint=str(i)) for i, item in enumerate(self.data)]
        self.receipt(self.plan, slot, data, **options)

    def confirm(self, *ids):
        with database.connect("app", write=True) as db:
            for identity in ids:
                store.assess(db, identity, "confirmed", "Verified", priority="normal")

    def repair_versions(self):
        item, = query.select([], project="app", repair=True)
        return {item["id"]: repair.finding(item)["version"]}

    def repair(self, versions, *, current=True, run="repair"):
        plan = dict(self.plan, kind="fix", id=run, versions=versions)
        return self.receipt(plan, "A-2", {"F-1": "resolved"}, current=current)

    def test_keep_independent_evidence(self):
        self.assertFalse(database.path("app").exists())
        self.record()
        self.record()
        self.record("A-2")
        self.assertEqual(query.select([], project="app"), [])
        self.assertEqual([x["id"] for x in query.index("app")], ["O-1", "O-2"])
        self.confirm("O-1", "O-2")
        issue, = query.select([], project="app")
        self.assertEqual([o["executor"] for o in issue["observations"]], ["native", "kimi"])
        self.assertEqual([e["action"] for e in issue["history"]], ["create", "link"])

    def reassessment(self, rows, partial=False):
        plan = dict(self.plan, kind="triage", id="reassess", group=1, origin=self.plan["id"],
                    versions=self.versions)
        attempt = records.assignment(plan, "A-1", 1).id + ("-partial" if partial else "")
        rows = [dict(row, attempt=attempt) for row in rows]
        self.receipt(plan, "A-1", rows, partial=partial)

    def pin_decisions(self):
        rows = triage.candidates([], "app", None, reassess=True)
        self.versions = triage.versions(rows)

    def linked_decisions(self, pause):
        self.data *= 2
        self.record()
        self.confirm("O-1", "O-2")
        with database.connect("app", write=True) as db:
            store.assess(db, "O-2", "rejected", "old decision")
        self.pin_decisions()
        rows = [dict(id="O-1", assessment="rejected", reason="wrong"),
                dict(id="O-2", assessment="confirmed", priority="high", reason="verified")]
        if pause:
            self.reassessment(rows[:1], partial=True)
        self.reassessment(rows)
        finding, = query.select([], project="app")
        self.assertEqual(finding["priority"], "high")
        self.assertEqual([o["assessments"][-1]["verdict"] for o in finding["observations"]],
                         ["rejected", "confirmed"])

    def test_linked_decisions_share_a_version(self):
        self.linked_decisions(False)

    def test_linked_decisions_resume_after_first_import(self):
        self.linked_decisions(True)

    def test_import_requires_every_observation_to_match_the_pinned_audit(self):
        self.record()
        self.plan["id"] = "two"
        self.record()
        self.pin_decisions()
        rows = [dict(id=key, assessment="rejected", reason="wrong") for key in self.versions]
        with self.assertRaisesRegex(CheckError, "restore the original project journal"):
            self.reassessment(rows)
        self.assertEqual(len(query.select([], project="app", assessment="pending")), 2)

    def test_import_checks_the_checkpoint_within_the_same_assignment(self):
        self.data *= 2
        self.record()
        self.pin_decisions()
        self.versions["O-2"]["checkpoint"] = self.versions["O-1"]["checkpoint"]
        rows = [dict(id=key, assessment="rejected", reason="wrong") for key in self.versions]
        with self.assertRaisesRegex(CheckError, "restore the original project journal"):
            self.reassessment(rows)
        self.assertEqual(len(query.select([], project="app", assessment="pending")), 2)

    def reverse_link(self, *, reverse=False, changed=False):
        self.data.append(dict(self.item, title="Another trace"))
        self.record()
        self.confirm("O-1")
        with database.connect("app", write=True) as db:
            store.assess(db, "O-2", "duplicate", "same", duplicate_of="O-1")
        self.pin_decisions()
        if changed:
            with database.connect("app", write=True) as db:
                store.assess(db, "O-2", "duplicate", "still same", duplicate_of="O-1")
        rows = [dict(id="O-1", assessment="duplicate", duplicate_of="O-2", reason="same"),
                dict(id="O-2", assessment="confirmed", priority="high", reason="verified")]
        self.reassessment(rows[::-1] if reverse else rows)
        actual = query.select([], project="app", assessment="all")
        expected = ["confirmed", "duplicate"] if changed else ["duplicate", "confirmed"]
        self.assertEqual([r["assessment"] for r in actual], expected)

    def test_reverse_duplicate_first(self):
        self.reverse_link()

    def test_reverse_confirmation_first(self):
        self.reverse_link(reverse=True)

    def test_stale_replacement_cannot_introduce_a_cycle(self):
        self.reverse_link(changed=True)

    def test_duplicate_matching_preserves_original_markdown_and_indentation(self):
        self.item.update(title="  Original\t", description="Example\r\n    code\r\n \n")
        self.record()
        self.data = [dict(self.item, title="Original", description="Example\n    code")]
        self.record("A-2")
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

    def test_only_confirmations_take_a_priority(self):
        self.record()
        with database.connect("app", write=True) as db:
            for verdict, priority in (("confirmed", "urgent"), ("rejected", "high")):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(
                        """INSERT INTO assessments(
                             observation,verdict,priority,reason,assessor,created
                           ) VALUES(1,?,?,'reason','{}',0)""", (verdict, priority),
                    )

    def test_project_owns_findings_through_triage_and_reopen(self):
        for origin, key in (("one", "O-1"), ("two", "O-2")):
            self.plan.update(id=origin)
            self.record()
            rows = triage.candidates([], "app", origin)
            plan = dict(self.plan, id=f"triage-{origin}", origin=origin, kind="triage",
                        versions=triage.versions(rows), group=1)
            data = [dict(id=key, assessment="confirmed", priority="normal", reason="verified",
                         attempt=records.assignment(plan, "A-1", 1).id)]
            self.receipt(plan, "A-1", data)
            counts = records.assessed(plan, False)
            self.assertEqual(counts["priorities"], dict(high=0, normal=1, low=0))
        item, = query.select([], project="app", run="two")
        self.assertEqual(item["id"], "F-1")
        self.assertEqual(self.repair(self.repair_versions()), {"F-1": "close"})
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
        self.repair(self.repair_versions(), run="latest")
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
        self.repair(self.repair_versions())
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
        versions = self.repair_versions()
        self.assertEqual(self.repair(versions), {"F-1": "close"})
        with database.connect("app", write=True) as db:
            store.transition(db, "F-1", "reopen", "again")
        self.assertEqual(self.repair(versions), {"F-1": "close"})
        item, = query.select([], project="app")
        self.assertEqual([n["action"] for n in item["history"]], ["create", "close", "reopen"])

    def test_replaying_checkpoint_after_closure_does_not_reopen_or_duplicate(self):
        self.record(partial=True)
        self.confirm("O-1")
        self.repair(self.repair_versions())
        self.record()
        self.assertFalse(query.select([], project="app"))
        closed, = query.select([], project="app", closed=True)
        self.assertEqual(len(closed["observations"]), 1)
        self.assertEqual(query.index("app"), [])

    def test_foreign_schema_is_never_rewritten(self):
        path = database.path("app")
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE unrelated (id INTEGER); PRAGMA user_version = 99")
        before = path.read_bytes()
        for write in (False, True):
            with self.assertRaisesRegex(CheckError, "unsupported journal schema"):
                with database.connect("app", write=write):
                    self.fail("unexpected database access")
        self.assertEqual(path.read_bytes(), before)

    def test_database_owner_rejects_misplaced_history(self):
        self.record()
        other = database.path("other")
        other.parent.mkdir()
        other.write_bytes(database.path("app").read_bytes())
        for write in (False, True):
            with self.assertRaisesRegex(CheckError, "does not belong"):
                with database.connect("other", write=write):
                    self.fail("misplaced journal opened")

    def test_confirmations_preserve_the_first_adopted_description_and_all_evidence(self):
        self.item.update(cause="Missing guard", trigger="Startup", effect="Crash", evidence="A")
        self.record()
        self.plan["id"] = "two"
        self.data = [dict(self.item, description="Other wording", evidence="B")]
        self.record("A-2")
        self.confirm("O-2")
        with database.connect("app", write=True) as db:
            store.assess(db, "O-1", "duplicate", "Same call", duplicate_of="O-2")
            store.assess(db, "O-1", "confirmed", "Independent", finding="F-1",
                         priority="high", attribution="existing", evidence="Trace")
        item, = query.select([], project="app", run="one")
        self.assertEqual((item["description"], item["priority"]), ("Other wording", "normal"))
        first, second = item["observations"]
        self.assertEqual((first["evidence"], second["evidence"]), ("A", "B"))
        duplicate, confirmation = first["assessments"]
        self.assertEqual(duplicate["duplicate_of"], "O-2")
        self.assertEqual(confirmation["attribution"], "existing")
        self.assertEqual(confirmation["evidence"], "Trace")
        self.assertEqual([event["observation"] for event in item["history"]], ["O-2", "O-1"])
