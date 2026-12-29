"""Compact review measurements written in the transaction that accepts the evidence."""

import json
from collections import Counter, defaultdict

from . import candidates, journal


def sample(review, iid, plan, *, complete=False):
    """Update a single plan across releases. A new review gets a new sample."""
    db = review.db
    passes = plan["passes"]
    if "sample" not in passes:
        v = plan["version"]
        passes["sample"] = db.execute("""
            INSERT INTO review_samples(scope,iid,version,base,head,action,kind,planned,files,
                                       request_url)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (review.scope, iid, v["id"], v["base"], v["head"], plan["action"],
              passes["scope"], passes.get("planned_at"), len(passes["paths"]),
              plan["request_url"])).lastrowid

    journal.save(db, plan)
    reports = {}
    decisions = passes.get("decisions", {})
    for role, result in passes["results"].items():
        counts = Counter(decisions[key]["status"] for key in result["ids"] if key in decisions)
        coverage = result.get("coverage", {})
        reports[role] = dict(role=result["role"], candidates=len(result["ids"]),
                             models=result.get("models", []),
                             issued=passes.get("issued_at", {}).get(role),
                             recorded=passes.get("recorded_at", {}).get(role),
                             reviewed=len(coverage.get("reviewed", ())),
                             skipped=len(coverage.get("skipped", ())), **counts)
    for attempt in passes.get("attempts", {}).values():
        report = reports.setdefault(attempt["role"], {})
        report.setdefault("attempts", []).append(dict(models=attempt["models"],
                                                      entries=attempt["entries"]))
    if complete:
        attribute(db, review.scope, iid, passes)
    db.execute("""
        UPDATE review_samples SET reports=?, finished=CASE WHEN ? THEN unixepoch() END
        WHERE id=? AND finished IS NULL
    """, (json.dumps(reports, separators=(",", ":")), complete, passes["sample"]))


def labels(db, sample_id, marker, finding):
    """Bind structured labels to the same intent that survives a lost forge response."""
    db.execute("""
        INSERT OR IGNORE INTO finding_stats(marker,sample,priority,blocker,attribution,test)
        VALUES (?,?,?,?,?,?)
    """, (marker, sample_id, finding.get("priority"), finding.get("blocker", False),
          finding.get("attribution"), finding.get("test", False)))


def attribute(db, scope, iid, passes):
    """Count each published cause once, regardless of which candidate was primary."""
    decisions = passes.get("decisions", {})
    published = {d["discussion"] for d in decisions.values() if d["status"] == "published"}
    current, carried = defaultdict(set), defaultdict(set)
    for key, report, _ in candidates.candidates(passes):
        if key not in decisions:
            continue
        decision = decisions[key]
        previous = passes.get("carried_candidates", {}).get(key)
        role = report["role"]
        primary = decisions[decision["candidate"]] if "candidate" in decision else decision
        tid = primary.get("discussion")
        if tid in published:
            (carried if previous else current)[tid].add(role)
    for tid in published:
        db.execute("""
            UPDATE finding_stats SET roles=?, carried=?
            WHERE sample=? AND marker IN (
                SELECT marker FROM finding_publications WHERE scope=? AND iid=? AND discussion=?
            )
        """, (",".join(sorted(current[tid])), ",".join(sorted(carried[tid])),
              passes["sample"], scope, iid, tid))


def verdict(db, scope, iid, discussion, status):
    """A later resolution invalidates the live verdict but must not erase its history."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='finding_stats'").fetchone():
        db.execute("""
            UPDATE finding_stats SET verdict=? WHERE marker IN (
                SELECT marker FROM finding_publications WHERE scope=? AND iid=? AND discussion=?
            )
        """, (status, scope, iid, discussion))
