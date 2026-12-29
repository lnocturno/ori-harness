"""Compact review measurements written in the transaction that accepts the evidence."""

from . import journal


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
    if complete:
        db.execute("UPDATE review_samples SET finished=unixepoch() WHERE id=? AND finished IS NULL",
                   (passes["sample"],))


def labels(db, sample_id, marker, finding):
    """Bind structured labels to the same intent that survives a lost forge response."""
    db.execute("""
        INSERT OR IGNORE INTO finding_stats(marker,sample,priority,blocker,attribution,test)
        VALUES (?,?,?,?,?,?)
    """, (marker, sample_id, finding.get("priority"), finding.get("blocker", False),
          finding.get("attribution"), finding.get("test", False)))


def verdict(db, scope, iid, discussion, status):
    """A later resolution invalidates the live verdict but must not erase its history."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='finding_stats'").fetchone():
        db.execute("""
            UPDATE finding_stats SET verdict=? WHERE marker IN (
                SELECT marker FROM finding_publications WHERE scope=? AND iid=? AND discussion=?
            )
        """, (status, scope, iid, discussion))
