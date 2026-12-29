"""Import observations, decisions and closures with their assignment receipts."""

import json

from ori.common.task_tree import require
from ori.investigation.runner import Assignment, Run
from ori.journal import database, query
from ori.journal import store as journal


def assignment(plan, slot, batch):
    run = Run(plan["repository"], plan["id"], plan["kind"], plan["request"],
              plan["started"], plan.get("deadline"))
    settings = plan["assignments"][slot]
    return Assignment(
        run, slot, batch, settings["role"], plan["base"], plan["context"], plan["scope"],
        settings["executor"], settings["model"], settings["effort"], settings["timeout"],
    )


def audit_brief(project, run):
    with database.connect(project) as db:
        row = db.execute(
            """SELECT request,scope FROM runs r JOIN assignments a ON a.run=r.id
               WHERE r.id=? AND kind='audit' AND role='auditor' LIMIT 1""", (run,),
        ).fetchone()
        require(row is not None, f"missing original audit brief for {run}")
        return dict(request=row["request"], scope=json.loads(row["scope"]))


def selection(items, *, repair=False):
    """Keep provenance and prior decisions out of independent assessment."""
    keys = ("id", "project", "path", "title", "description", "cause", "trigger", "effect")
    rows = []
    for item in items:
        row = {k: item[k] for k in keys if k in item}
        observations = [item]
        if repair:
            observations = item["observations"]
            latest = max((o["assessments"][-1] for o in observations), key=lambda a: a["id"])
            fields = (*keys, "base", "head", "mr", "thread", "evidence")
            reports = []
            for obs in observations:
                report = {k: obs[k] for k in fields if k in obs}
                decision = obs["assessments"][-1]
                report["assessment"] = {k: decision[k] for k in ("reason", "evidence")
                                        if k in decision}
                reports.append(report)
            row.update(reports[0], id=item["id"], priority=item["priority"],
                       assessment_reason=latest["reason"], observations=reports)
        evidence = [o["evidence"] for o in observations if o.get("evidence")]
        if evidence:
            row["evidence"] = evidence
        rows.append(row)
    return rows


def import_observations(db, plan, assignment, actor, data):
    known = set(plan.get("known_ids", ()))
    known.update(item["id"] for item in plan.get("earlier_findings", ()))
    for item in data:
        if known and any(
            f"O-{m['id']}" in known
            and all(m[k] == item.get(k) for k in ("cause", "trigger", "effect", "evidence"))
            for m in journal.matching(db, item)
        ):
            continue
        attempt = item["attempt"]
        require(db.execute("SELECT 1 FROM attempts WHERE assignment=? AND id=?",
                           (assignment, attempt)).fetchone(), "unknown audit attempt")
        journal.observe(db, "audit", plan["base"], item, dict(actor, attempt=attempt),
                        assignment=assignment, checkpoint=item["checkpoint"])


def import_decisions(db, plan, assignment, actor, data):
    # Replacing a previous duplicate can unblock a link visited earlier.
    pending = list(data)
    while pending:
        deferred = []
        for item in pending:
            other = item.get("duplicate_of")
            if other and journal.duplicate_cycle(db, journal.number(item["id"], "O"),
                                                 journal.number(other, "O")):
                deferred.append(item)
                continue
            import_decision(db, plan, assignment, actor, item)
        if len(deferred) == len(pending):
            break
        pending = deferred


def import_decision(db, plan, assignment, actor, item):
    key = item["id"]
    obs = journal.number(key, "O")
    version, = db.execute(
        "SELECT coalesce(max(id),0) FROM assessments WHERE observation=?", (obs,)
    ).fetchone()
    if item.get("priority") and key in plan["finding_versions"]:
        current, = db.execute(
            """SELECT max(h.id) FROM finding_history h JOIN links l ON h.finding=l.finding
               WHERE l.observation=? AND h.assignment IS NOT ?""", (obs, assignment),
        ).fetchone()
        if current != plan["finding_versions"][key]:
            return
    if plan["versions"][key] == version:
        require(db.execute("SELECT 1 FROM attempts WHERE assignment=? AND id=?",
                           (assignment, item["attempt"])).fetchone(), "unknown triage attempt")
        journal.assess(db, key, item["assessment"], item["reason"],
                       assessor=dict(actor, attempt=item["attempt"]),
                       priority=item.get("priority"), assignment=assignment,
                       evidence=item.get("evidence"), attribution=item.get("attribution"),
                       duplicate_of=item.get("duplicate_of"))


def close(db, plan, assignment, actor, closures, current):
    status = {}
    for key, reason in closures.items():
        if not current:
            status[key] = "base-changed"
            continue
        row = db.execute(
            """SELECT max(h.id) FROM finding_history h JOIN findings f ON f.id=h.finding
               WHERE f.id=? AND f.status='open'""", (journal.number(key, "F"),),
        ).fetchone()
        if row[0] and row[0] == plan.get("versions", {}).get(key):
            journal.transition(db, key, "close", reason, actor=actor, assignment=assignment)
            status[key] = "close"
        else:
            status[key] = "finding-changed"
    return status


def record(plan, batch, slot, data, *, current=True, partial=False, workspace=None):
    """Import evidence and mark its assignment in one writer transaction."""
    task = assignment(plan, slot, batch)
    with database.connect(task.run.project, write=True) as db:
        saved = db.execute(
            "SELECT status,imported FROM assignments WHERE id=?", (task.id,)
        ).fetchone()
        require(saved and (partial or saved["status"] == "completed"),
                "missing assignment result")
        if saved["imported"]:
            if task.role == "repair":
                done = db.execute(
                    "SELECT finding FROM finding_history WHERE assignment=? AND action='close'",
                    (task.id,),
                )
                closed = {f"F-{n[0]}" for n in done}
                return {k: "close" if k in closed else "skipped" for k in data}
            return
        if not partial:
            db.execute("UPDATE assignments SET imported=1 WHERE id=?", (task.id,))
        attempt = db.execute(
            "SELECT id FROM attempts WHERE assignment=? ORDER BY number DESC LIMIT 1", (task.id,)
        ).fetchone()
        if workspace is not None:
            # Load the workspace under the writer lock so a concurrent resume
            # cannot commit a newer attempt between this read and comparison.
            job = json.loads((workspace / "job.json").read_bytes())
            task.verify_workspace(workspace, job)
            task.register(db)
            history = [row.get("id") for row in job.get("history", [])]
            recorded = [row[0] for row in db.execute(
                "SELECT id FROM attempts WHERE assignment=? ORDER BY number", (task.id,)
            )]
            require(history and all(map(journal.text, history))
                    and history[:len(recorded)] == recorded, "stale assignment history")
            # begin() saves the workspace before sync() appends the new attempt.
            if (job["status"] == "running" and saved["status"] != "completed"
                    and len(history) == len(recorded) + 1):
                return
            require(history == recorded, "stale assignment history")
        actor = dict(role=task.role, executor=task.executor, model=task.model, effort=task.effort,
                     base=task.base, run=task.run.id, batch=batch, context=task.context,
                     attempt=attempt["id"])
        if task.role == "repair":
            return close(db, plan, task.id, actor, data, current)
        if task.role == "assessor":
            import_decisions(db, plan, task.id, actor, data)
        else:
            import_observations(db, plan, task.id, actor, data)


def assessed(plan, reports):
    slot = next(iter(plan["assignments"]))
    task = assignment(plan, slot, plan["group"])
    with database.connect(plan["repository"]) as db:
        if not db.execute(
            "SELECT id FROM assignments WHERE id=? AND imported", (task.id,)
        ).fetchone():
            return None
        counts = dict.fromkeys(journal.ASSESSMENTS, 0)
        priorities = dict.fromkeys(journal.PRIORITIES, 0)
        decisions = {}
        for n, verdict, priority, reason, other, evidence, attribution in db.execute(
            """SELECT observation,verdict,priority,reason,duplicate_of,evidence,attribution
               FROM assessments WHERE assignment=?""",
            (task.id,),
        ):
            counts[verdict] += 1
            if priority:
                priorities[priority] += 1
            if reports:
                decision = dict(assessment=verdict, priority=priority, reason=reason)
                if other:
                    decision["duplicate_of"] = f"O-{other}"
                if evidence:
                    decision["evidence"] = evidence
                if attribution:
                    decision["attribution"] = attribution
                decisions[f"O-{n}"] = decision
        result = dict(counts=counts, priorities=priorities)
        if reports:
            result["decisions"] = decisions
        return result


def verify_completed(task, job):
    with database.connect(task.run.project) as db:
        history = db.execute(
            "SELECT id,status FROM attempts WHERE assignment=? ORDER BY number", (task.id,)
        ).fetchall()
    require(job["status"] == "completed" and history and history[-1]["status"] == "completed"
            and [(r["id"], r.get("status")) for r in job["history"]]
            == [(r["id"], r["status"]) for r in history], "cannot replace a finished attempt")


def recorded_rounds(project, run):
    with database.connect(project) as db:
        if db is None:
            return {}
        return dict(db.execute(
            """SELECT slot, max(batch) FROM assignments
               WHERE run=? AND role='auditor' AND imported GROUP BY slot""", (run,),
        ))


def earlier_observations(project, run, name, number):
    with database.connect(project) as db:
        rows = db.execute(
            """SELECT o.id, o.path, o.title FROM observations o
               JOIN assignments p ON p.id=o.assignment
               WHERE p.run=? AND p.slot=? AND p.batch<? ORDER BY o.id""",
            (run, name, number),
        )
        return [query.index_entry(dict(row, id=f"O-{row['id']}")) for row in rows]


def results(project, run):
    with database.connect(project) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT o.id, p.id assignment, p.executor, p.model, p.batch FROM observations o
               JOIN assignments p ON o.assignment=p.id
               WHERE p.run=? ORDER BY p.batch, p.slot, o.id""", (run,),
        )
        return [dict(row, id=f"O-{row['id']}") for row in rows]
