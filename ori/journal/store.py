"""Append observations and assessments. Track accepted issues independently."""

import json
import re
import sqlite3
import time

from ori.common.task_tree import require
from ori.journal import database

ASSESSMENTS = ("pending", "confirmed", "rejected", "duplicate")
PRIORITIES = ("high", "normal", "low")
ID = re.compile(r"[OF]-[1-9][0-9]*")
QUALIFIED = re.compile(r"([a-z][a-z0-9-]*):([OF]-[1-9][0-9]*)")
MANUAL = {"role": "manual"}


def local(project, value):
    if match := QUALIFIED.fullmatch(value):
        require(not project or match[1] == project, f"{value} belongs to another project")
        return match[1], match[2]
    require(project and ID.fullmatch(value), "specify a project and an O- or F- ID")
    return project, value


def number(identity, prefix):
    require(ID.fullmatch(identity) and identity.startswith(prefix), f"expected {prefix}- ID")
    return int(identity[2:])


def text(value):
    return isinstance(value, str) and value.strip() and "\0" not in value


def validate_observation(item, files):
    require(isinstance(item, dict) and "id" not in item, "report only new observations")
    require(text(item.get("path")) and item["path"] in files, "expected a tracked finding path")
    for key in ("cause", "trigger", "effect", "evidence"):
        require(key not in item or text(item[key]), f"expected text for {key}")
    require(
        text(item.get("title"))
        and len(item["title"].splitlines()) == 1
        and text(item.get("description")),
        "expected a one-line title and Markdown description",
    )


def validate_decision(action, priority, reason, duplicate_of=None, *, triage=False):
    require(action in ASSESSMENTS and text(reason), "invalid decision or missing reason")
    if priority is not None:
        require(action == "confirmed" and priority in PRIORITIES,
                "only confirmed observations take priority high, normal or low")
    elif triage:
        require(action != "confirmed", "triage requires a priority for confirmed observations")
    if action == "duplicate":
        require(duplicate_of, "duplicate requires another observation")
        number(duplicate_of, "O")
    else:
        require(duplicate_of is None, "only duplicate takes a reference")


def observe(db, source, base, item, provenance, *, assignment=None, checkpoint=None):
    row = db.execute(
        """INSERT INTO observations(source,base,created,path,title,description,cause,
                                    trigger,effect,evidence,provenance,assignment,checkpoint)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(assignment, checkpoint) DO NOTHING RETURNING id""",
        (source, base, time.time(), item["path"], item["title"], item["description"],
         item.get("cause"), item.get("trigger"), item.get("effect"), item.get("evidence"),
         json.dumps(provenance), assignment, checkpoint),
    ).fetchone()
    return row[0] if row else None


def matching(db, item):
    """Compare transport whitespace without modifying the original Markdown."""
    def body(value):
        return value.replace("\r\n", "\n").rstrip(" \t\r\n")

    rows = db.execute(
        """SELECT o.id, o.source, o.base, o.description, o.cause, o.trigger, o.effect, o.evidence,
                  f.id AS finding, f.status FROM observations o
           LEFT JOIN links l ON l.observation=o.id LEFT JOIN findings f ON f.id=l.finding
           WHERE o.path=? AND trim(o.title, char(9,10,13,32))=? ORDER BY o.id""",
        (item["path"], item["title"].strip(" \t\r\n")),
    )
    expected = body(item["description"])
    return [row for row in rows if body(row["description"]) == expected]


def existing(db, item):
    return next((r["finding"] for r in matching(db, item) if r["status"] == "open"), None)


def event(db, finding, action, actor, reason, *, assessment=None, assignment=None):
    db.execute(
        """INSERT INTO finding_history(finding,action,actor,reason,created,assessment,assignment)
           VALUES (?,?,?,?,?,?,?)""",
        (finding, action, json.dumps(actor), reason, time.time(), assessment, assignment),
    )


def duplicate_cycle(db, obs, other, sample=None):
    """Project links and each independent PR assessment form separate graphs."""
    seen = {obs}
    while other is not None:
        if other in seen:
            return True
        seen.add(other)
        row = db.execute(
            """SELECT duplicate_of FROM assessments WHERE observation=?
               AND json_extract(assessor,'$.sample') IS ? ORDER BY id DESC LIMIT 1""",
            (other, sample),
        ).fetchone()
        other = row[0] if row else None
    return False


def assess(db, identity, verdict, reason, *, priority=None, assessor=MANUAL, assignment=None,
           duplicate_of=None, attribution=None, evidence=None, finding=None):
    """Record a verdict. Supplying a priority also accepts the issue for tracking."""
    validate_decision(verdict, priority, reason, duplicate_of)
    obs = number(identity, "O")
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT o.*, l.finding FROM observations o LEFT JOIN links l ON o.id=l.observation
           WHERE o.id=?""", (obs,),
    ).fetchone()
    require(row, f"unknown observation {identity}")
    target = row["finding"]
    if finding:
        require(priority, "linking a finding requires a confirmation with priority")
        requested = number(finding, "F")
        require(target in (None, requested), "observation already belongs to another finding")
        target = requested
    other = None
    if duplicate_of:
        other = number(duplicate_of, "O")
        found = db.execute("SELECT 1 FROM observations WHERE id=?", (other,)).fetchone()
        require(other != obs and found, "expected another observation")
        require(not duplicate_cycle(db, obs, other, assessor.get("sample")), "duplicate cycle")
    decision = db.execute(
        """INSERT INTO assessments(observation,verdict,reason,priority,assessor,created,
                                   assignment,duplicate_of,attribution,evidence)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (obs, verdict, reason, priority, json.dumps(assessor), time.time(), assignment,
         other, attribution, evidence),
    ).lastrowid
    action = "assess"
    if priority:
        if not target:
            target = existing(db, row)
        if not target:
            target = db.execute(
                "INSERT INTO findings(origin,priority,status) VALUES (?,?,'open')",
                (obs, priority),
            ).lastrowid
            action = "create"
        elif not row["finding"]:
            issue = db.execute(
                "SELECT 1 FROM findings WHERE id=? AND status='open'", (target,)
            ).fetchone()
            require(issue, "no such open finding")
            action = "link"
        else:
            db.execute("UPDATE findings SET priority=? WHERE id=?", (priority, target))
        if not row["finding"]:
            db.execute("INSERT INTO links VALUES (?,?)", (obs, target))
    if target and "sample" not in assessor:
        event(db, target, action, assessor, reason, assessment=decision, assignment=assignment)
    return dict(id=identity, assessment_id=decision, verdict=verdict,
                finding=f"F-{target}" if target else None,
                created=action == "create")


def transition(db, identity, action, reason, *, actor=MANUAL, assignment=None):
    key = number(identity, "F")
    require(action in ("close", "reopen"), "expected close or reopen")
    require(text(reason), "explain the decision")
    before, after = ("open", "closed") if action == "close" else ("closed", "open")
    row = db.execute(
        """SELECT o.* FROM findings f JOIN observations o ON o.id=f.origin
           WHERE f.id=? AND f.status=?""", (key, before),
    ).fetchone()
    require(row, f"no such {before} finding")
    if action == "reopen":
        linked = db.execute(
            "SELECT o.* FROM observations o JOIN links l ON l.observation=o.id WHERE l.finding=?",
            (key,),
        )
        require(not any(existing(db, item) for item in linked),
                "an identical finding is already open")
    db.execute("UPDATE findings SET status=? WHERE id=?", (after, key))
    event(db, key, action, actor, reason, assignment=assignment)
    return dict(id=identity, state=after)


def saved(db, project, key, created):
    row = db.execute(
        """SELECT o.base, f.priority, f.status FROM findings f
           JOIN observations o ON o.id=f.origin WHERE f.id=?""", (key,),
    ).fetchone()
    return dict(id=f"F-{key}", project=project, base=row["base"], created=created,
                state=row["status"], priority=row["priority"])


def add(project, base, item, priority, reason, *, mr=None, finding=None):
    """A thread stays on its first finding across retries, changed wording and new heads."""
    validate_decision("confirmed", priority, reason)
    with database.connect(project, write=True, create=True) as db:
        if mr:
            prior = db.execute(
                """SELECT l.finding, max(d.head=? AND d.base=?) AS seen FROM discussions d
                   JOIN links l ON l.observation=d.observation WHERE d.mr=? AND d.thread=?
                   GROUP BY l.finding""", (mr["head"], base, mr["mr"], mr["thread"]),
            ).fetchone()
            if prior:
                result = saved(db, project, prior["finding"], False)
                require(finding in (None, result["id"]), "thread already linked elsewhere")
                if prior["seen"] or result["state"] == "closed":
                    return result
                finding = result["id"]
        elif not finding and (key := existing(db, item)):
            fields = ("cause", "trigger", "effect", "evidence")
            if any(row["finding"] == key and row["source"] == "manual" and row["base"] == base
                   and all(row[k] == item.get(k) for k in fields) for row in matching(db, item)):
                return saved(db, project, key, False)
            finding = f"F-{key}"
        source = "mr" if mr else "manual"
        obs = observe(db, source, base, item, {"role": source})
        result = assess(db, f"O-{obs}", "confirmed", reason, priority=priority, finding=finding)
        if mr:
            db.execute("INSERT INTO discussions VALUES (?,?,?,?,?)",
                       (mr["mr"], mr["thread"], mr["head"], base, obs))
        return saved(db, project, number(result["finding"], "F"), result["created"])


def priority_counts(items):
    counts = dict.fromkeys(PRIORITIES, 0)
    for item in items:
        counts[item["priority"]] += 1
    return counts
