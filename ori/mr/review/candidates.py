"""Account for every private reviewer candidate before completing a review."""

from ori.journal import query

from . import evidence


def candidates(passes):
    for key, entry in passes.get("carried_candidates", {}).items():
        yield key, entry, entry["finding"]
    for report in (passes.get("in_progress", {}) | passes["results"]).values():
        for key, finding in zip(report["ids"], report["findings"], strict=True):
            yield key, report, finding


def pending(passes):
    decisions = passes.get("decisions", {})
    return [key for key, _, _ in candidates(passes) if key not in decisions]


def unassessed(passes, *, retry=False):
    assessed = passes.get("assessments", {})
    return [key for key in pending(passes)
            if key not in assessed or (retry and assessed[key]["verdict"] == "pending")]


def confirmed(passes, key):
    assessment = passes.get("assessments", {}).get(key)
    if not assessment or assessment["verdict"] != "confirmed":
        raise ValueError(f"{key} requires independent confirmation on this revision")
    return assessment


def versions(db, keys):
    origins = query.review_origins(db, (int(key[2:]) for key in keys))
    return {f"O-{number}": version for number, (_, version) in origins.items()}


def carry(db, plan):
    """Keep unresolved evidence across pushes without crediting old passes."""
    if not plan or plan.get("finished"):
        return {}
    if "passes" not in plan:
        return plan.get("carried_candidates", {})
    passes = plan["passes"]
    unresolved = set(pending(passes))
    unresolved.update([key for key, row in passes.get("decisions", {}).items()
                       if row.get("candidate") in unresolved])
    pins = versions(db, unresolved)
    saved = {}
    for key, result, finding in candidates(passes):
        if key not in unresolved:
            continue
        if key in passes.get("carried_candidates", {}):
            entry = dict(result)
        else:
            entry = dict(version=pins[key], role=result["role"], slot=result["slot"],
                         agent=result["agent"], models=evidence.finding_models(passes, key),
                         finding=finding)
        if assessment := passes.get("assessments", {}).get(key):
            entry["reason"] = assessment["reason"]
        saved[key] = entry
    return saved


def refresh_duplicates(passes, discussions):
    """Reopen duplicates when the supporting conversation has changed."""
    if not passes:
        return False
    decisions = passes.get("decisions", {})
    evidence = passes.get("duplicate_snapshots", {})
    stale = {
        key for key, decision in decisions.items()
        if decision["status"] == "duplicate" and "discussion" in decision
        and (decision["discussion"] not in discussions
             or evidence.get(key) != discussions[decision["discussion"]])
    }
    # A primary can point to a discussion, never to another candidate.
    stale.update([key for key, decision in decisions.items() if decision.get("candidate") in stale])
    for key in stale:
        decisions.pop(key)
        passes["assessments"].pop(key)
        evidence.pop(key, None)
    return bool(stale)


def decide(passes, updates, discussions):
    """Only policy exclusions and current discussion matches belong to the coordinator."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("supply decisions keyed by candidate ID")
    decisions = passes.setdefault("decisions", {})
    for key, row in updates.items():
        if not isinstance(row, dict):
            raise ValueError(f"invalid decision for {key}")
        confirmed(passes, key)
        if row.get("status") == "private":
            if (set(row) != {"status", "reason"} or not isinstance(row["reason"], str)
                    or not row["reason"].strip()):
                raise ValueError(f"{key} requires a policy reason")
        elif row.get("status") == "duplicate":
            tid = row.get("discussion")
            if not isinstance(tid, str) or tid not in discussions:
                raise ValueError(f"{key} needs a confirmed duplicate discussion")
            row = row.copy()
            if row.pop("discussion_at", None) != discussions[tid]:
                raise ValueError(f"{key} needs the current discussion_at from claimed show")
            if set(row) != {"status", "discussion"}:
                raise ValueError(f"unexpected fields for {key}")
            passes.setdefault("duplicate_snapshots", {})[key] = discussions[tid]
        else:
            raise ValueError("use private or duplicate with a discussion")
        if key in decisions and decisions[key] != row:
            raise ValueError(f"{key} already has a final decision")
        decisions[key] = row
