"""Account for every private reviewer candidate before completing a review."""

from . import evidence


def candidates(passes):
    for key, entry in passes.get("carried_candidates", {}).items():
        yield key, entry, entry["finding"]
    for role, result in (passes.get("in_progress", {}) | passes["results"]).items():
        for index, finding in enumerate(result.get("findings", ()), 1):
            yield f"{role}-{index}", result, finding


def pending(passes):
    decisions = passes.get("decisions", {})
    return [key for key, _, _ in candidates(passes)
            if decisions.get(key, {}).get("status", "deferred") == "deferred"]


def carry(plan):
    """Keep unresolved evidence across pushes without crediting old passes."""
    if not plan or plan.get("finished"):
        return {}
    if "passes" not in plan:
        return plan.get("carried_candidates", {})
    passes = plan["passes"]
    unresolved = set(pending(passes))
    saved = {}
    for key, result, finding in candidates(passes):
        if key not in unresolved:
            continue
        if key in passes.get("carried_candidates", {}):
            entry = dict(result)
            name = key
        else:
            entry = dict(id=passes["ids"][key], version=plan["version"],
                         source=key, agent=result["agent"],
                         models=evidence.finding_models(passes, key), finding=finding)
            name = f"v{plan['version']['id']}-{key}"
            # A change of scope or target can replace a plan at the same version.
            if name in saved:
                prefix = name
                index = 2
                while name in saved:
                    name = f"{prefix}-{index}"
                    index += 1
        if decision := passes.get("decisions", {}).get(key):
            entry["reason"] = decision["reason"]
        saved[name] = entry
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
        evidence.pop(key, None)
    return bool(stale)


def decide(passes, updates, discussions, published):
    """Validate a batch, including references between candidates in the batch."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("supply decisions keyed by candidate ID")
    refresh_duplicates(passes, discussions)
    known = {key for key, _, _ in candidates(passes)}
    previous = passes.get("decisions", {})
    decisions = {**previous, **updates}
    for key, row in updates.items():
        if key not in known or not isinstance(row, dict):
            raise ValueError(f"unknown candidate or invalid decision: {key}")
        status = row.get("status")
        if status in ("rejected", "deferred"):
            if (set(row) != {"status", "reason"} or not isinstance(row["reason"], str)
                    or not row["reason"].strip()):
                raise ValueError(f"{key} requires a reason")
        elif status == "duplicate" and "candidate" in row:
            other = row["candidate"]
            primary = decisions.get(other) if isinstance(other, str) else None
            if (set(row) != {"status", "candidate"} or not isinstance(primary, dict)
                    or "candidate" in primary or primary.get("status") == "deferred"):
                raise ValueError(f"{key} needs a decided primary candidate")
        elif status in ("published", "duplicate"):
            tid = row.get("discussion")
            # The receipt proves publication even if the forge later omits the
            # thread. Completion accounts for missing registered threads.
            confirmed = published if status == "published" else discussions
            if not isinstance(tid, str) or tid not in confirmed:
                raise ValueError(f"{key} needs a confirmed {status} discussion")
            if status == "duplicate":
                # Keep the existing journal format, with snapshots stored separately.
                row = row.copy()
                if row.pop("discussion_at", None) != discussions[tid]:
                    raise ValueError(f"{key} needs the current discussion_at from claimed show")
                decisions[key] = row
            if set(row) != {"status", "discussion"}:
                raise ValueError(f"unexpected fields for {key}")
        else:
            raise ValueError(f"invalid candidate decision: {key}")
        old = previous.get(key)
        if old and old["status"] != "deferred" and old != row:
            raise ValueError(f"{key} already has a final decision")
    passes["decisions"] = decisions
    for key, row in updates.items():
        if row["status"] == "duplicate" and "discussion" in row:
            passes.setdefault("duplicate_snapshots", {})[key] = discussions[row["discussion"]]
