"""Record audit checkpoints, assessment and repair receipts in the issue journal."""

import json
import time

from ori.common.task_tree import require
from ori.journal import store as journal
from ori.project import registry


def run_root():
    return registry.state_file().parent / "audit/runs"


def save_brief(db, run, plan):
    """Keep the original question once across checkpoints, rounds and executors."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS audit_briefs (run TEXT PRIMARY KEY, brief TEXT NOT NULL)"
    )
    brief = dict(request=plan["request"], scope=plan["scope"])
    db.execute(
        "INSERT INTO audit_briefs VALUES (?, ?) ON CONFLICT(run) DO NOTHING",
        (run, json.dumps(brief, ensure_ascii=False)),
    )


def audit_brief(root, run):
    with journal.connect(root) as db:
        row = db.execute("SELECT brief FROM audit_briefs WHERE run=?", (run,)).fetchone()
        require(row is not None, f"missing original audit brief for {run}")
        return json.loads(row["brief"])


def selection(items, *, repair=False):
    """Keep provenance in the journal and prior decisions out of independent assessment."""
    keys = ("id", "project", "path", "title", "description")
    if repair:
        keys += ("base", "assessment_reason", "priority")
    rows = []
    for item in items:
        row = {k: item[k] for k in keys if k in item}
        evidence = [
            n["evidence"] for n in item["notes"]
            if n["action"] in ("found", "update") and n["evidence"]
        ]
        if evidence:
            row["evidence"] = evidence
        rows.append(row)
    return rows


def observe(db, project, receipt, item, known_ids):
    fields = (item["path"], item["title"], item["description"])
    # A checkpoint may have joined another executor's finding before it closed.
    matches = journal.matching(db, project, *fields, receipt)
    # An issue known at dispatch may have been closed while this audit was running.
    if any(journal.code(row["id"]) in known_ids for row in matches):
        return
    row = next((r for r in matches if r["finding"] or r["closed_by"] is None), None)
    number = row["id"] if row else journal.insert(db, project, receipt, item)
    journal.note(db, number, receipt, "found", item.get("evidence", ""))


def record(root, plan, batch, name, report, data, *, finished=None, current=True, partial=False):
    """Merge checkpoints into one pass. A finalized pass is immutable on replay."""
    model = plan["models"][name]
    kind = plan["kind"]
    if partial:
        kind = "triage-partial" if kind == "triage" else "checkpoint"
    project = plan["repository"]
    with journal.connect(root, write=True) as db:
        details = dict(executor=name, batch=batch, model=model["model"], effort=model["effort"],
                       report=str(report))
        if plan.get("context"):
            details["context"] = plan["context"]
        cursor = db.execute(
            """INSERT INTO sources(project,base,source,kind,finished,details,reference,run)
               VALUES (?,?,'audit',?,?,?,?,?) ON CONFLICT(project,source,reference)
               DO UPDATE SET kind=excluded.kind, finished=excluded.finished,
                             details=excluded.details
               WHERE sources.kind IN ('checkpoint','triage-partial') RETURNING id""",
            (project, plan["base"], kind, finished or time.time(), json.dumps(details),
             json.dumps([plan["id"], batch, name]), plan["id"]),
        )
        row = cursor.fetchone()
        if plan["kind"] == "fix":
            if row is None:
                # The SQLite transaction committed before the delivery receipt was saved.
                done = db.execute(
                    """SELECT finding FROM notes JOIN sources ON notes.receipt=sources.id
                       WHERE run=? AND details->>'batch'=? AND details->>'executor'=?
                       AND action='close'""",
                    (plan["id"], batch, name),
                )
                closed = {journal.code(n[0]) for n in done}
                return {k: "close" if k in closed else "skipped" for k in data}
            return journal.close(
                db, plan.get("versions", {}), project, row[0], data, current
            )
        if row is None:
            return
        receipt = row[0]
        if plan["kind"] == "triage":
            for item in data:
                identity = item["id"]
                number = int(identity[2:])
                if db.execute(
                    """SELECT 1 FROM findings WHERE id=? AND project=?
                       AND closed_by IS NULL AND ?=(SELECT count(*) FROM notes WHERE finding=?)""",
                    (number, project, plan["versions"][identity], number),
                ).fetchone():
                    action, reason = item["assessment"], item["reason"]
                    priority = item.get("priority")
                    journal.validate_decision(action, priority, reason)
                    journal.note(db, number, receipt, action, reason, priority)
            return
        save_brief(db, plan["id"], plan)
        known_ids = set(plan.get("known_ids", ()))
        known_ids.update(item["id"] for item in plan.get("earlier_findings", ()))
        for item in data:
            observe(db, project, receipt, item, known_ids)


def assessed(root, plan, reports):
    """Keep reasons out of normal status and distinguish a missing receipt from all skipped."""
    with journal.connect(root) as db:
        row = db.execute(
            "SELECT id FROM sources WHERE kind='triage' AND run=? AND details->>'batch'=?",
            (plan["id"], plan["group"]),
        ).fetchone()
        if not row:
            return None
        counts = dict.fromkeys(journal.ASSESSMENTS, 0)
        priorities = dict.fromkeys(journal.PRIORITIES, 0)
        for action, priority, count in db.execute(
            "SELECT action,priority,count(*) FROM notes WHERE receipt=? GROUP BY 1,2", (row["id"],)
        ):
            counts[action] += count
            if action == "accepted":
                priorities[priority] += count
        result = dict(counts=counts, priorities=priorities)
        if reports:
            result["decisions"] = {
                journal.code(n): dict(assessment=action, priority=priority, reason=why)
                for n, action, priority, why in db.execute(
                    "SELECT finding,action,priority,evidence FROM notes WHERE receipt=?",
                    (row["id"],),
                )
            }
        return result


def recorded_rounds(root, run):
    """Only final receipts count, even for reports without findings."""
    with journal.connect(root) as db:
        if db is None:
            return {}
        return dict(
            db.execute(
                """SELECT details->>'executor', MAX(details->>'batch') FROM sources
                   WHERE run=? AND kind='audit' GROUP BY 1""",
                (run,),
            )
        )


def earlier_findings(root, run, name, number):
    """A continuation sees only its own earlier rounds, even in a mixed audit."""
    with journal.connect(root) as db:
        rows = db.execute(
            """SELECT DISTINCT f.id, f.path, f.title FROM findings f
               JOIN notes n ON n.finding=f.id JOIN sources p ON p.id=n.receipt
               WHERE p.run=? AND p.details->>'executor'=? AND p.details->>'batch'<?
                 AND n.action='found'
               ORDER BY f.id""",
            (run, name, number),
        )
        return [
            journal.index_entry(dict(row, id=journal.code(row["id"])))
            for row in rows
        ]


def results(root, run):
    with journal.connect(root) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT DISTINCT n.finding, n.action, p.details->>'executor', p.details->>'batch'
               FROM notes n JOIN sources p ON n.receipt=p.id
               WHERE p.run=? ORDER BY 4, 3, n.finding""",
            (run,),
        )
        return [
            dict(id=journal.code(num), action=act, executor=name, batch=batch)
            for num, act, name, batch in rows
        ]
