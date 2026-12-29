"""Private, assignment-scoped reviewer observations and their MR history."""

import json
from pathlib import Path

from ori.investigation import journal as private
from ori.mr.review import candidates, evidence, history, workspace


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


def report_findings(plan, role, ids):
    """Check this attempt's receipts while retaining evidence from earlier attempts."""
    if errors := plan.get("checkpoint_errors", {}).get(role):
        raise ValueError("invalid checkpoints: " + ", ".join(errors))
    expected = plan.get("receipts", {}).get(role, {})
    if (not all(isinstance(value, str) for value in ids)
            or sorted(ids) != sorted(expected)):
        raise ValueError("report each journal ID returned by add in this assignment once")
    review = plan["passes"]
    report = review["results"].get(role) or review.get("in_progress", {}).get(role)
    return report["findings"] if report else []


def collect(review, iid, plan, *, expires=None, stop=()):
    """Reconcile private receipts under the MR writer lock, even without a report."""
    if not plan.get("issued") or plan.get("finished"):
        return
    saved = plan["passes"]
    changed = set()
    for role, task in plan["issued"].items():
        if role in saved["results"] or role in plan.get("stopped", ()):
            continue
        path = Path(task["assignment"])
        folder = path.parent
        try:
            with private.lock(folder):
                if role in stop:
                    path.unlink(missing_ok=True)
                elif expires is not None:
                    private.issue(folder, "reviewer", folder.name, expires=expires)
                rows, errors = workspace.checkpoints(folder)
        except FileNotFoundError:
            rows, errors = {}, ["missing assignment directory"]
        except NotADirectoryError:
            rows, errors = {}, ["assignment path is not a directory"]
        receipts = plan.setdefault("receipts", {}).setdefault(role, {})
        if rows or receipts:
            report = saved.setdefault("in_progress", {}).setdefault(
                role, dict(agent=role, findings=[])
            )
            findings = report["findings"]
            for key, index in receipts.items():
                if rows.get(key) != findings[index]:
                    errors.append(f"{key}: changed or missing checkpoint")
            for key, finding in rows.items():
                if key not in receipts:
                    if finding not in findings:
                        findings.append(finding)
                    receipts[key] = findings.index(finding)
                    changed.add(role)
        failures = plan.setdefault("checkpoint_errors", {})
        if errors:
            failures[role] = errors
        else:
            failures.pop(role, None)
    if changed:
        save(review.db, review.scope, iid, plan)
        for role in changed:
            evidence.observe(plan, role)
        history.record(review.db, review.scope, iid, saved)


def seal(plan, role):
    """Reject an incomplete report if a final add raced with collection."""
    if task := plan.get("issued", {}).get(role):
        path = Path(task["assignment"])
        with private.lock(path.parent):
            rows, errors = workspace.checkpoints(path.parent)
            receipts = plan.get("receipts", {}).get(role, {})
            findings = plan["passes"]["results"][role]["findings"]
            if errors or rows != {key: findings[n] for key, n in receipts.items()}:
                raise ValueError("review checkpoints changed, collect the complete report")
            path.unlink(missing_ok=True)
