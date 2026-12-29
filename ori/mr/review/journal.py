"""Private, assignment-scoped reviewer observations and their MR history."""

import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from ori.mr.review import candidates, evidence, history, passes
from ori.mr.state import ReviewJournal, mr_write


def sample(review, iid, plan, *, complete=False):
    """Update a single plan across releases. A new review gets a new sample."""
    db = review.db
    passes = plan["passes"]
    if "sample" not in passes:
        v = plan["version"]
        passes["sample"] = db.execute("""
            INSERT INTO review_samples(scope,iid,version,base,head,action,kind,planned,files)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (review.scope, iid, v["id"], v["base"], v["head"], plan["action"],
              passes["scope"], passes.get("planned_at"), len(passes["paths"]))).lastrowid

    save(db, review.scope, iid, plan)
    history.record(db, review.scope, iid, passes, complete=complete)


def save(db, scope, iid, plan):
    """Keep immutable evidence and record decisions independently of claim lifetime."""
    review = plan["passes"]
    sample = review["sample"]
    ids = review.setdefault("ids", {})
    for key, source, finding in candidates.candidates(review):
        if key not in ids:
            if key in review.get("carried_candidates", {}):
                ids[key] = source["id"]
            else:
                number = db.execute("""
                    INSERT INTO review_entries(scope,iid,sample,role,worker,agent,finding)
                    VALUES (?,?,?,?,?,?,?) RETURNING id
                """, (scope, iid, sample, key.partition("-")[0], plan.get("worker"),
                      source["agent"], json.dumps(finding))).fetchone()[0]
                ids[key] = f"R-{number}"
        decision = review.get("decisions", {}).get(key)
        if key in review.get("verifications", {}):
            decision = dict(decision, reason=review["verifications"][key])
        ready = review.get("ready", {})
        marker = None
        if ready.get("candidate") == key:
            decision = dict(status="confirmed", reason=ready["reason"])
            marker = ready.get("marker")
        db.execute("""
            INSERT INTO review_decisions(entry,sample,name,decision,marker) VALUES (?,?,?,?,?)
            ON CONFLICT(entry,sample) DO UPDATE SET decision=excluded.decision,
                                                    marker=excluded.marker
            WHERE decision IS NOT excluded.decision OR marker IS NOT excluded.marker
        """, (int(ids[key][2:]), sample, key, json.dumps(decision) if decision else None, marker))


def entries(db, scope, iid):
    """Load only this account's findings, including decisions on later pushes."""
    records = {}
    rows = db.execute("""
        SELECT e.id,e.role,e.worker,e.agent,e.finding,e.created,d.sample,s.base,s.head,
               d.name,d.decision,t.discussion,t.root_note,f.verdict,
               json_extract(s.reports, '$."' || e.role || '"')
        FROM review_entries e JOIN review_decisions d ON d.entry=e.id
        JOIN review_samples s ON s.id=d.sample
        LEFT JOIN finding_publications t ON t.scope=e.scope AND t.iid=e.iid
            AND (t.marker=d.marker OR t.discussion=json_extract(d.decision, '$.discussion'))
        LEFT JOIN finding_stats f ON f.marker=t.marker
        WHERE e.scope=? AND e.iid=? ORDER BY e.id,d.sample
    """, (scope, iid))
    for row in rows:
        number, role, worker, agent, raw, created = row[:6]
        sample, base, head, key, choice, discussion, root, verdict, metadata = row[6:]
        identity = f"R-{number}"
        if identity not in records:
            report = json.loads(metadata or "{}")
            models = evidence.entry_models(identity, report.get("attempts", ()), report)
            records[identity] = dict(id=identity, role=role, worker=worker, agent=agent,
                                     finding=json.loads(raw), created=created, models=models,
                                     history=[])
        record = records[identity]
        decision = json.loads(choice) if choice else dict(status="pending")
        if root is not None:
            # A push may have retired the claim before a lost response was recovered.
            if decision["status"] == "confirmed":
                decision.update(status="published", discussion=discussion)
            decision.update(root_note=root, latest_verdict=verdict)
        record["history"].append(dict(sample=sample, base=base, head=head,
                                      candidate=key, decision=decision))
    return records


def snapshot(review, item):
    records = entries(review.db, review.scope, item["iid"])
    for record in records.values():
        del record["worker"], record["agent"]
    for thread in item["discussions"]:
        if any(not n.get("system") for n in thread["notes"]):
            identity = "T-" + thread["id"]
            records[identity] = dict(id=identity, discussion=thread)
    return records


def issue(db, scope, iid, token, role, sample, records):
    """One frozen view per issued role. Never hand a child the claim token."""
    key = uuid.uuid4().hex
    db.execute("""
        INSERT INTO review_access VALUES (?,?,?,?,?,?,?)
    """, (key, scope, iid, token, role, sample, json.dumps(records)))
    return key


def report_findings(plan, role, ids):
    """Check this attempt's receipts while retaining evidence from earlier attempts."""
    expected = plan.get("assignment_ids", {}).get(role, [])
    if (not all(isinstance(value, str) for value in ids)
            or sorted(ids) != sorted(expected)):
        raise ValueError("report each journal ID returned by add in this assignment once")
    review = plan["passes"]
    report = review["results"].get(role) or review.get("in_progress", {}).get(role)
    return report["findings"] if report else []


def browse(records, action, selector):
    if action == "show":
        if selector not in records:
            raise ValueError("unknown entry in this assignment")
        return records[selector]
    if action not in ("list", "search") or (action == "search" and not selector.strip()):
        raise ValueError("expected list, show ID or search TEXT")
    items = []
    for key, row in records.items():
        if action == "search" and selector.casefold() not in json.dumps(
                row, ensure_ascii=False).casefold():
            continue
        if "finding" in row:
            finding = row["finding"]
            latest = row["history"][-1]
            items.append(dict(id=key, cause=finding["cause"], location=finding["location"],
                              head=latest["head"], status=latest["decision"]["status"]))
        else:
            thread = row["discussion"]
            root = next(n for n in thread["notes"] if not n.get("system"))
            items.append(dict(id=key, status=thread["status"], outdated=thread.get("outdated"),
                              title=root["body"][:180]))
    return items


def request(path, action, selector="", finding=None):
    """Use only the existing journal selected by the issuing coordinator."""
    assignment = json.loads(path.read_text())
    if (not isinstance(assignment, dict) or set(assignment) != {"database", "key"}
            or not isinstance(assignment["database"], str)):
        raise ValueError("invalid review assignment file")
    uri = Path(assignment["database"]).as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        return Assignment(db, assignment["key"]).request(action, selector, finding)


class Assignment:
    def __init__(self, db, key):
        if not isinstance(key, str):
            raise ValueError("expected an assignment key")
        row = db.execute("SELECT scope,iid FROM review_access WHERE access=?", (key,)).fetchone()
        if not row:
            raise ValueError("unknown or expired assignment")
        self.scope, self.iid = row
        self.db = db
        self.state = ReviewJournal(db, self.scope)
        self.key = key

    def request(self, action, selector="", finding=None):
        return self.run(self.iid, action, selector, finding)

    @mr_write
    def run(self, iid, action, selector, finding):
        row = self.db.execute("""
            SELECT a.token,a.role,a.sample,a.snapshot,c.plan
            FROM review_access a JOIN claims c USING(scope,iid,token)
            WHERE access=? AND c.expires>unixepoch()
        """, (self.key,)).fetchone()
        if not row:
            raise ValueError("inactive reviewer assignment")
        token, role, sample, raw, payload = row
        plan = json.loads(payload)
        review = plan.get("passes", {})
        if (plan.get("finished") or review.get("sample") != sample
                or role not in plan.get("issued", ()) or role in review["results"]):
            raise ValueError("reviewer assignment has ended")
        progress = review.setdefault("in_progress", {})
        report = progress.setdefault(role, dict(agent=role, findings=[]))
        if action != "add":
            if not isinstance(selector, str):
                raise ValueError("expected an entry ID or search text")
            records = json.loads(raw)
            for index, value in enumerate(report["findings"], 1):
                name = f"{role}-{index}"
                key = review["ids"][name]
                if key in records:
                    continue
                records[key] = dict(id=key, finding=value, history=[dict(
                    candidate=name, head=plan["version"]["head"],
                    decision=review.get("decisions", {}).get(name, dict(status="pending")))])
            return browse(records, action, selector)
        if plan["action"] == "follow_up":
            raise ValueError("a discussion follow-up accepts verdicts only")
        passes.validate_findings([finding])
        saved = report["findings"]
        with self.db:
            if finding not in saved:
                saved.append(finding)
                save(self.db, self.scope, iid, plan)
            identity = review["ids"][f"{role}-{saved.index(finding) + 1}"]
            ids = plan.setdefault("assignment_ids", {}).setdefault(role, [])
            if identity not in ids:
                ids.append(identity)
                evidence.observe(plan, role)
                history.record(self.db, self.scope, iid, review)
                self.state.save_plan(iid, token, plan)
        return dict(id=identity)
