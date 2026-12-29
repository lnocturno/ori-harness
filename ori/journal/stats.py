"""Summarize local assignments, observations and distinct confirmed causes."""

import json
import sqlite3
from collections import Counter, defaultdict

from ori.agents.execution import valid_tokens
from ori.common.task_tree import require
from ori.journal import database, query
from ori.storage import paths


def journals(project):
    names = [project] if project else (folder.name for folder in paths.projects())
    for name in names:
        with database.connect(name) as db:
            if db is not None:
                yield db


def status(project):
    projects = {}
    total = Counter(pending=0, high=0, normal=0, low=0, closed=0)
    for db in journals(project):
        name, = db.execute("SELECT project FROM owner").fetchone()
        counts = Counter(dict.fromkeys(total, 0))
        counts["pending"], = db.execute("""
            SELECT count(*) FROM observation_state o LEFT JOIN assessments a ON a.id=o.assessment
            WHERE coalesce(a.verdict,'pending')='pending'
        """).fetchone()
        counts.update(dict(db.execute("""
            SELECT CASE WHEN status='closed' THEN 'closed' ELSE priority END, count(*)
            FROM findings GROUP BY 1
        """)))
        projects[name] = counts
        total.update(counts)
    return dict(projects=projects, total=total)


def counters():
    return Counter(assignments=0, completed=0, interrupted=0, attempts=0,
                   interrupted_attempts=0, measured=0, metered=0, elapsed_seconds=0,
                   execution_seconds=0, observations=0, pending=0, rejected=0, duplicate=0,
                   confirmed=0, solo=0, published=0, withdrawn=0, blockers=0, tokens=Counter())


def dimensions(result, project, source, role, model):
    yield result["total"]
    yield result["projects"][project]
    yield result["sources"][source]
    yield result["roles"][role]
    if model:
        yield result["models"][model]


def work(db, result, name, source, mr):
    """Charge each attempt once and use only the last attempt for assignment status."""
    rows = db.execute("""
        SELECT r.kind, a.role, a.status, t.id, t.status, t.elapsed_seconds,
               t.execution_seconds, t.usage, t.number=(SELECT max(number) FROM attempts
                   WHERE assignment=a.id),
               CASE WHEN r.kind='review' THEN
                   json_array_length(t.response,'$.coverage.reviewed') END,
               CASE WHEN r.kind='review' THEN
                   (SELECT count(*) FROM json_each(t.response,'$.coverage.skipped')) END
        FROM assignments a JOIN runs r ON r.id=a.run JOIN attempts t ON t.assignment=a.id
        WHERE (? IS NULL OR r.kind='review' AND r.id IN (
            SELECT 'review-' || id FROM review_samples WHERE iid=?))
    """, (mr, mr))
    models = {}
    for kind, role, state, key, outcome, elapsed, seconds, raw, last, reviewed, skipped in rows:
        category = "audit" if kind == "triage" else kind
        if source and source != category:
            continue
        usage = json.loads(raw or "{}")
        models[key] = model = query.measured_model(usage)
        for counts in dimensions(result, name, category, role, model):
            if last:
                counts["assignments"] += 1
                counts["completed"] += state == "completed"
                counts["interrupted"] += state in ("paused", "interrupted")
            counts["attempts"] += 1
            counts["interrupted_attempts"] += outcome in ("paused", "interrupted")
            counts["elapsed_seconds"] += elapsed or 0
            if seconds is not None:
                counts["measured"] += 1
                counts["execution_seconds"] += seconds
            if valid_tokens(usage.get("tokens")):
                counts["metered"] += 1
                counts["tokens"].update(usage["tokens"])
            if reviewed is not None:
                counts["reviewed"] += reviewed
                counts["skipped"] += skipped
    return models


def causes(rows, receipts):
    """Group only explicit links within one project. Titles and paths are not identities."""
    parent = {}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for row in rows:
        key = row["id"]
        links = [key]
        if row["duplicate_of"]:
            links.append(row["duplicate_of"])
        if row["finding"]:
            links.append(("finding", row["finding"]))
        if row["thread"]:
            links.append((row["scope"], row["iid"], row["thread"]))
        if row["mr"]:
            links.append(("mr", row["mr"], row["mr_thread"]))
        for receipt in receipts[key]:
            links.append((receipt["scope"], receipt["iid"], receipt["discussion"]))
            links.append(("mr", receipt["request_url"], receipt["discussion"]))
        for link in links:
            parent.setdefault(link, link)
            parent[root(link)] = root(key)
    groups = defaultdict(list)
    for row in rows:
        groups[root(row["id"])].append(row)
    return groups.values()


def discoveries(db, result, name, models, source, mr):
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    receipts = defaultdict(list)
    for receipt in cursor.execute("""
        SELECT observation,scope,iid,discussion,request_url,verdict,blocker
        FROM review_history WHERE discussion IS NOT NULL
            AND json_extract(decision,'$.status') IN ('confirmed','published')
    """):
        receipts[receipt["observation"]].append(receipt)
    rows = cursor.execute("""
        SELECT o.id, o.source, coalesce(p.role,o.source) role,
               json_extract(o.provenance,'$.attempt') attempt, l.finding,
               coalesce(a.verdict,'pending') verdict, a.duplicate_of,
               h.scope, h.iid,
               coalesce(h.discussion,json_extract(h.decision,'$.discussion')) thread,
               d.mr, d.thread mr_thread
        FROM observation_state o LEFT JOIN assignments p ON p.id=o.assignment
        LEFT JOIN links l ON l.observation=o.id
        LEFT JOIN assessments a ON a.id=o.assessment
        LEFT JOIN review_history h ON h.observation=o.id AND h.sample=o.sample
        LEFT JOIN discussions d ON d.observation=o.id
    """).fetchall()
    for group in causes(rows, receipts):
        contributors = set()
        confirmed = published = withdrawn = blocker = False
        for row in group:
            role, origin, verdict = row["role"], row["source"], row["verdict"]
            # Establish the cause from all project evidence before filtering credit.
            confirmed |= verdict == "confirmed"
            for receipt in receipts[row["id"]]:
                if mr is not None and receipt["iid"] != mr:
                    continue
                published = True
                withdrawn |= receipt["verdict"] == "withdrawn"
                blocker |= bool(receipt["blocker"])
            if (source and source != origin) or (mr is not None and row["iid"] != mr):
                continue
            model = models.get(row["attempt"], "unknown") if row["attempt"] else None
            for counts in dimensions(result, name, origin, role, model):
                counts["observations"] += 1
                if verdict != "confirmed":
                    counts[verdict] += 1
            if verdict not in ("confirmed", "duplicate"):
                continue
            contributors.add((origin, role, model))
        if not confirmed or not contributors:
            continue
        sources, roles, names = map(set, zip(*contributors))
        groups = [result["total"], result["projects"][name]]
        groups.extend(result["sources"][s] for s in sources)
        for field, labels in (("roles", roles), ("models", names)):
            for label in labels:
                if label is None:
                    continue
                counts = result[field][label]
                groups.append(counts)
                if len(labels) == 1 and label != "unknown":
                    counts["solo"] += 1
        for counts in groups:
            counts["confirmed"] += 1
            counts["published"] += published
            counts["withdrawn"] += withdrawn
            counts["blockers"] += blocker
        if published:
            result["overlap"][",".join(sorted(roles))] += 1


def reviews(db, result, mr):
    totals = result["reviews"]
    plans, finished = db.execute("""
        SELECT count(*), count(finished) FROM review_samples WHERE ? IS NULL OR iid=?
    """, (mr, mr)).fetchone()
    totals.update(plans=plans, finished=finished)
    for blocker, verdict in db.execute("""
        SELECT f.blocker,f.verdict FROM finding_stats f
        JOIN finding_publications p ON p.marker=f.marker
        WHERE p.discussion IS NOT NULL AND (? IS NULL OR p.iid=?)
    """, (mr, mr)):
        totals["published"] += 1
        totals["blockers"] += blocker
        result["verdicts"][verdict or "unknown"] += 1


def report(snapshots, *, source=None, mr=None):
    result = {k: defaultdict(counters) for k in ("projects", "sources", "roles", "models")}
    result.update(total=counters(), overlap=Counter(), verdicts=Counter(),
                  reviews=Counter(plans=0, finished=0, published=0, blockers=0))
    for db in snapshots:
        name, = db.execute("SELECT project FROM owner").fetchone()
        models = work(db, result, name, source, mr)
        discoveries(db, result, name, models, source, mr)
        if source in (None, "review"):
            reviews(db, result, mr)
    return result


def run(project, source, mr):
    require(mr is None or (project and mr > 0 and source in (None, "review")),
            "--mr requires --project, a positive request number and source review")
    result = report(journals(project), source=source, mr=mr)
    if source in (None, "review"):
        from ori.mr import activity

        with activity.reader() as ledger:
            result["dispatch"] = activity.review_stats(ledger, project=project, iid=mr)
    return result
