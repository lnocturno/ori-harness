"""Private, assignment-scoped reviewer observations and their MR history."""

import json
import time
from pathlib import Path

from ori.investigation import journal as private
from ori.investigation import runner
from ori.journal import query, store
from ori.mr.review import candidates, evidence, workspace


def capture(db, plan, task, report, finding, checkpoint):
    """Import one private receipt into the project journal under the claim lock."""
    location = finding["location"]
    item = dict(finding, path=location.partition(":")[0], title=finding["cause"],
                description=f'{finding["trigger"]} — {finding["effect"]}',
                evidence=json.dumps(finding["evidence"], ensure_ascii=False))
    origin = dict(attempt=task["attempt"], location=location, worker=plan.get("worker"),
                  role=task["role"], slot=task["slot"], sample=plan["passes"]["sample"])
    number = store.observe(db, "review", plan["version"]["head"], item, origin,
                           assignment=task["id"], checkpoint=checkpoint)
    if number is None:
        raise ValueError("review checkpoint already imported")
    report["ids"].append(f"O-{number}")


def save(db, plan):
    """A later revision gets its own decision about the original observation."""
    review = plan["passes"]
    sample = review["sample"]
    # Interrupted reviewers may leave observations without a terminal report.
    for task in plan.get("issued", {}).values():
        attempt = task["attempt"]
        if models := review.get("attempts", {}).get(attempt, {}).get("models"):
            db.execute("""
                UPDATE attempts SET usage=json_set(usage, '$.models', json(:models))
                WHERE id=:id AND json_extract(usage, '$.models') IS NOT json(:models)
            """, dict(id=attempt, models=json.dumps(models)))
    for key, _, _ in candidates.candidates(review):
        decision = review.get("decisions", {}).get(key)
        if key in review.get("verifications", {}):
            decision = dict(decision, reason=review["verifications"][key])
        ready = review.get("ready") or review.get("awaiting_receipt", {})
        marker = None
        if ready.get("candidate") == key:
            decision = dict(status="confirmed", reason=ready["reason"])
            marker = ready.get("marker")
        assessment = review.get("assessments", {}).get(key, {}).get("id")
        db.execute("""
            INSERT INTO review_decisions(observation,sample,assessment,decision,marker,
                                         prior_assessment)
            VALUES (?1,?2,?3,?4,?5,
                    coalesce((SELECT max(id) FROM assessments WHERE observation=?1),0))
            ON CONFLICT(observation,sample) DO UPDATE SET assessment=excluded.assessment,
                decision=excluded.decision, marker=excluded.marker
            WHERE assessment IS NOT excluded.assessment OR decision IS NOT excluded.decision
                OR marker IS NOT excluded.marker
        """, (int(key[2:]), sample, assessment, json.dumps(decision) if decision else None, marker))


def entries(db, scope, iid):
    """Load only this account's findings, including decisions on later pushes."""
    records = {}
    rows = db.execute("""
        SELECT o.id,o.provenance,o.cause,o.trigger,o.effect,o.evidence,o.created,
               json_extract(a.usage, '$.agent'),json_extract(a.usage, '$.models')
        FROM observations o JOIN attempts a ON a.id=json_extract(o.provenance, '$.attempt')
        WHERE o.id IN (SELECT d.observation FROM review_decisions d
                       JOIN review_samples s ON s.id=d.sample WHERE s.scope=? AND s.iid=?)
        ORDER BY o.id
    """, (scope, iid))
    for number, raw, cause, trigger, effect, refs, created, agent, models in rows:
        identity = f"O-{number}"
        origin = json.loads(raw)
        finding = dict(location=origin["location"], cause=cause, trigger=trigger,
                       effect=effect, evidence=json.loads(refs))
        records[identity] = dict(id=identity, role=origin["role"], slot=origin["slot"],
                                 worker=origin["worker"], agent=agent, finding=finding,
                                 created=created, models=json.loads(models or "[]"), history=[])
    for key, entry in query.reviews(db, (int(k[2:]) for k in records)):
        records[f"O-{key}"]["history"].append(entry)
    return records


def snapshot(review, item, sample):
    records = entries(review.db, review.scope, item["iid"])
    for record in records.values():
        del record["worker"], record["agent"]
        # Current triage can link an older observation to a peer's private evidence.
        history = record["history"]
        if history[-1]["sample"] == sample:
            current = history.pop()
            if not history:
                # The originating slot can still recover its own observation.
                history.append(dict(sample=sample, head=current["head"],
                                    decision=dict(status="pending")))
        # A receipt from an earlier revision can carry a peer's latest verdict.
        for entry in history:
            entry["decision"].pop("latest_verdict", None)
    fields = ("id", "status", "outdated", "notes", "seen_at")
    for thread in item["discussions"]:
        if any(not n.get("system") for n in thread["notes"]):
            identity = "T-" + thread["id"]
            public = {key: thread[key] for key in fields if key in thread}
            records[identity] = dict(id=identity, discussion=public)
    return records


def report_findings(plan, role, ids):
    """Check this attempt's receipts while retaining evidence from earlier attempts."""
    if errors := plan.get("checkpoint_errors", {}).get(role):
        raise ValueError("invalid checkpoints: " + ", ".join(errors))
    expected = plan.get("receipts", {}).get(role, {})
    if (not isinstance(ids, list) or not all(isinstance(value, str) for value in ids)
            or sorted(ids) != sorted(expected)):
        raise ValueError("report each journal ID returned by add in this assignment once")
    review = plan["passes"]
    report = review["results"].get(role) or review.get("in_progress", {}).get(role)
    return report["findings"] if report else []


def recover_usage(folder, selected, errors):
    """The launcher atomically publishes this receipt before taking the MR lock."""
    path = folder / "execution/usage.json"
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError
        usage = json.loads(path.read_bytes())
        if (not isinstance(usage, dict) or not store.text(usage.get("session"))
                or any(usage.get(k) != selected[k] for k in ("model", "effort"))
                or not isinstance(usage.get("execution_seconds"), (int, float))):
            raise ValueError
        return usage
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        errors.append("invalid execution/usage.json")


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
        verdicts = {}
        try:
            with private.lock(folder):
                if role in stop:
                    path.unlink(missing_ok=True)
                elif expires is not None:
                    private.issue(folder, "reviewer", folder.name, expires=expires)
                rows, verdicts, errors = workspace.checkpoints(folder, task.get("threads", {}))
        except FileNotFoundError:
            rows, errors = {}, ["missing assignment directory"]
        except NotADirectoryError:
            rows, errors = {}, ["assignment path is not a directory"]
        receipts = plan.setdefault("receipts", {}).setdefault(role, {})
        if rows or receipts or verdicts:
            report = saved.setdefault("in_progress", {}).setdefault(
                role, dict(agent=None, role=task["role"], slot=role, findings=[], ids=[])
            )
            if verdicts:
                votes = report.setdefault("thread_verdicts", {})
                for tid, verdict in verdicts.items():
                    if tid not in votes:
                        votes[tid] = verdict
                        changed.add(role)
                    elif votes[tid] != verdict:
                        errors.append(f"{tid}: changed discussion verdict")
            findings = report["findings"]
            for key, index in receipts.items():
                if rows.get(key) != findings[index]:
                    errors.append(f"{key}: changed or missing checkpoint")
            for key, finding in rows.items():
                if key not in receipts:
                    if finding not in findings:
                        capture(review.db, plan, task, report, finding, key)
                        findings.append(finding)
                    receipts[key] = findings.index(finding)
                    changed.add(role)
        if role in stop:
            usage = None
            if task["executor"] != "native":
                usage = recover_usage(folder, saved["assignments"][role], errors)
                if usage:
                    evidence.observe(plan, role, [usage["model"]])
                    changed.add(role)
            partial = dict(thread_verdicts=verdicts) if verdicts else None
            runner.finish(review.db, task["attempt"], time.time(), usage=usage, response=partial)
        failures = plan.setdefault("checkpoint_errors", {})
        if errors:
            failures[role] = errors
        else:
            failures.pop(role, None)
    for role in changed:
        evidence.observe(plan, role)
    return bool(changed)


def seal(plan, role):
    """Reject an incomplete report if a final add raced with collection."""
    task = plan["issued"][role]
    path = Path(task["assignment"])
    with private.lock(path.parent):
        threads = task.get("threads", {})
        rows, verdicts, errors = workspace.checkpoints(path.parent, threads)
        if threads:
            saved = plan["passes"]["results"][role]["thread_verdicts"]
            if verdicts != {tid: saved[tid] for tid in threads}:
                raise ValueError("review verdicts changed, collect the complete report")
        receipts = plan.get("receipts", {}).get(role, {})
        findings = plan["passes"]["results"][role]["findings"]
        if errors or rows != {key: findings[n] for key, n in receipts.items()}:
            raise ValueError("review checkpoints changed, collect the complete report")
        path.unlink(missing_ok=True)
