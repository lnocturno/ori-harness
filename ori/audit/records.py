"""Import audit checkpoints and retain one completion receipt per pass."""

import json
import time

from ori.common.task_tree import require
from ori.journal import database, query
from ori.journal import store as journal
from ori.storage import paths


def run_root():
    return paths.state() / "audit/runs"


def audit_brief(project, run):
    with database.connect(project) as db:
        row = db.execute("SELECT brief FROM audit_briefs WHERE run=?", (run,)).fetchone()
        require(row is not None, f"missing original audit brief for {run}")
        return json.loads(row["brief"])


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
    brief = dict(request=plan["request"], scope=plan["scope"])
    db.execute(
        "INSERT INTO audit_briefs VALUES (?, ?) ON CONFLICT(run) DO NOTHING",
        (plan["id"], json.dumps(brief, ensure_ascii=False)),
    )
    known = set(plan.get("known_ids", ()))
    known.update(item["id"] for item in plan.get("earlier_findings", ()))
    for item in data:
        if known and any(
            f"O-{m['id']}" in known
            and all(m[k] == item.get(k) for k in ("cause", "trigger", "effect", "evidence"))
            for m in journal.matching(db, item)
        ):
            continue
        journal.observe(db, "audit", plan["base"], item, actor, assignment=assignment,
                        checkpoint=item["checkpoint"])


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
        journal.assess(db, key, item["assessment"], item["reason"], assessor=actor,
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


def record(plan, batch, name, report, data, *, finished=None, current=True, partial=False):
    """Import once under the same writer lock that protects version comparisons."""
    model = plan["models"][name]
    kind = plan["kind"]
    with database.connect(plan["repository"], write=True, create=kind == "audit") as db:
        actor = dict(role=kind, executor=name, model=model["model"], effort=model["effort"],
                     base=plan["base"], run=plan["id"], batch=batch)
        if plan.get("context"):
            actor["context"] = plan["context"]
        params = (plan["id"], batch, name)
        row = db.execute(
            """INSERT INTO audit_passes(run,batch,executor,kind,complete,finished,report)
               VALUES (?,?,?,?,?,?,?) ON CONFLICT(run,batch,executor)
               DO UPDATE SET complete=excluded.complete, finished=excluded.finished,
                             report=excluded.report
               WHERE NOT audit_passes.complete RETURNING id""",
            (*params, kind, not partial, finished or time.time(), str(report)),
        ).fetchone()
        if row is None:
            if kind == "fix":
                done = db.execute(
                    """SELECT finding FROM finding_history h
                       JOIN audit_passes p ON p.id=h.assignment
                       WHERE run=? AND batch=? AND executor=? AND action='close'""", params,
                )
                closed = {f"F-{n[0]}" for n in done}
                return {k: "close" if k in closed else "skipped" for k in data}
            return
        if kind == "fix":
            return close(db, plan, row[0], actor, data, current)
        if kind == "triage":
            import_decisions(db, plan, row[0], actor, data)
        else:
            import_observations(db, plan, row[0], actor, data)


def assessed(plan, reports):
    with database.connect(plan["repository"]) as db:
        row = db.execute(
            "SELECT id FROM audit_passes WHERE kind='triage' AND run=? AND batch=? AND complete",
            (plan["id"], plan["group"]),
        ).fetchone()
        if not row:
            return None
        counts = dict.fromkeys(journal.ASSESSMENTS, 0)
        priorities = dict.fromkeys(journal.PRIORITIES, 0)
        decisions = {}
        for n, verdict, priority, reason, other, evidence, attribution in db.execute(
            """SELECT observation,verdict,priority,reason,duplicate_of,evidence,attribution
               FROM assessments WHERE assignment=?""",
            (row["id"],),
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


def recorded_rounds(project, run):
    with database.connect(project) as db:
        if db is None:
            return {}
        return dict(db.execute(
            """SELECT executor, max(batch) FROM audit_passes
               WHERE run=? AND kind='audit' AND complete GROUP BY executor""", (run,),
        ))


def earlier_observations(project, run, name, number):
    with database.connect(project) as db:
        rows = db.execute(
            """SELECT o.id, o.path, o.title FROM observations o
               JOIN audit_passes p ON p.id=o.assignment
               WHERE p.run=? AND p.executor=? AND p.batch<? ORDER BY o.id""",
            (run, name, number),
        )
        return [query.index_entry(dict(row, id=f"O-{row['id']}")) for row in rows]


def results(project, run):
    with database.connect(project) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT o.id, p.executor, p.batch FROM observations o
               JOIN audit_passes p ON o.assignment=p.id
               WHERE p.run=? ORDER BY p.batch, p.executor, o.id""", (run,),
        )
        return [dict(id=f"O-{n}", executor=name, batch=batch) for n, name, batch in rows]
