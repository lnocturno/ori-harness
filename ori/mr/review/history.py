"""Compact review measurements written in the transaction that accepts the evidence."""

import json
from collections import Counter, defaultdict


def record(db, scope, iid, passes, *, complete=False):
    decisions = defaultdict(Counter)
    for key, decision in passes.get("decisions", {}).items():
        if key not in passes.get("carried_candidates", {}):
            decisions[key.partition("-")[0]][decision["status"]] += 1
    reports = {}
    for role, result in passes["results"].items():
        coverage = result.get("coverage", {})
        reports[role] = dict(candidates=len(result["findings"]), models=result.get("models", []),
                             issued=passes.get("issued_at", {}).get(role),
                             recorded=passes.get("recorded_at", {}).get(role),
                             reviewed=len(coverage.get("reviewed", ())),
                             skipped=len(coverage.get("skipped", ())), **decisions[role])
    for attempt in passes.get("attempts", {}).values():
        report = reports.setdefault(attempt["role"], {})
        report.setdefault("attempts", []).append(dict(models=attempt["models"],
                                                      entries=attempt["entries"]))
    if complete:
        attribute(db, scope, iid, passes)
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
    for key, decision in decisions.items():
        previous = passes.get("carried_candidates", {}).get(key)
        role = (previous["source"] if previous else key).partition("-")[0]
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
