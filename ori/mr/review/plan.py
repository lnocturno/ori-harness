"""Decide the MR action and the next reviewer round without I/O."""

from ori.mr.model import LINEAGE, older
from ori.mr.review import candidates

FINISHED = ("clean", "findings", "partial")
FIRST = {"code", "tests", "kernel"}
FIRST_LIMIT = 3
FILE_LIMIT = 6
THREAD_LIMIT = 3


def attempt_limit(role, review):
    role = role_of(role)
    if role == "threads":
        return THREAD_LIMIT
    if role == "series":
        return FILE_LIMIT - review.get("first_rounds", 0)
    return FIRST_LIMIT


def charge_first(plan, role):
    """Charge a parallel batch once, on its first report or confirmed interruption."""
    if role_of(role) in FIRST and not plan.get("first_counted"):
        review = plan["passes"]
        review["first_rounds"] = review.get("first_rounds", 0) + 1
        plan["first_counted"] = True


def first_slots(roles):
    return {s for s in roles if role_of(s) in FIRST}


def first_ready(review):
    results = {role_of(s) for s in review["results"]}
    production = {"code", "kernel"}.intersection(review["required"])
    return "tests" in results and (not production or bool(production.intersection(results)))


def exhausted(review, role):
    count = (review.get("first_rounds", 0) if role_of(role) in FIRST
             else review.get("interruptions", {}).get(role, 0))
    return role not in review["results"] and count >= attempt_limit(role, review)


def batch(roles):
    """Threads shares either file round and never delays the transition to Series."""
    if first_slots(roles):
        return [r for r in roles if role_of(r) != "series"]
    return list(roles)


def outcome(*, partial, opened):
    """Classify a finished review separately from its coverage."""
    if partial:
        return "partial"
    return "findings" if opened else "clean"


def role_of(slot):
    """Planner slot names are the role followed by an optional replica number."""
    return slot.rstrip("0123456789")


def can_review_incrementally(last, item):
    return bool(last and last["kind"] == "reviewed" and same_line(last, item))


def same_line(last, item):
    current, previous = item["version"], last["version"]
    return (current["id"] != previous["id"] and not older(item, last)
            and all(current[key] == previous[key] for key in LINEAGE))


def series_reference(saved, item):
    """Continue an unfinished initial review across pushes without inventing a checkpoint."""
    if saved and not saved.get("finished") and saved["action"] != "follow_up":
        passes = saved.get("passes", {})
        if (saved["action"] == "full_review" and passes and first_ready(passes)
                and same_line(saved, item)):
            return saved["version"]
        if saved.get("initial_version") and same_line(saved, item):
            return saved["initial_version"]
    return None


def classify(item, last, claim, *, review_existing, include_own, user_id, now):
    version = item["version"]
    plan = claim[1] if claim else None
    same_revision = plan and plan["version"] == version
    unfinished = plan and not plan.get("finished")
    # A push invalidates the old owner's writes immediately. Keep its slot
    # until the owner stops its reviewers and releases it, or the lease expires.
    leased = claim and claim[0] > now and (same_revision or unfinished)
    if item["state"] != "open" or item["draft"]:
        reason = "ineligible"
    elif leased:
        reason = "in_progress"
    elif not include_own and item["author"]["id"] == user_id:
        reason = "own_mr"
    elif not version:
        reason = "diff_pending"
    elif same_revision and unfinished:
        reason = "unfinished"
    elif series_reference(plan, item):
        reason = "continue_series"
    elif not last:
        reason = "new"
    elif version != last["version"]:
        reason = "changed"
    elif last["kind"] == "reviewed" and (
        item.get("changed_agent_threads")
        or item.get("pending_resolutions")
        or item.get("pending_publications")
    ):
        reason = "threads_changed"
    elif last["kind"] == "reviewed" and item.get("missing_agent_threads"):
        reason = "missing_threads"
    elif (
        last["kind"] == "reviewed"
        and "discussions" in item
        and not last.get("report_omitted")
        and not item["completion_note_id"]
    ):
        reason = "completion_pending"
    else:
        reason = last["kind"]
    action = None
    if reason == "unfinished":
        action = plan["action"]
    elif reason in ("threads_changed", "missing_threads", "completion_pending"):
        action = "follow_up"
    elif reason == "continue_series" or (
        reason == "changed" and can_review_incrementally(last, item)
    ):
        action = "incremental_review"
    elif reason in ("new", "changed") or (reason == "baseline" and review_existing):
        action = "full_review"
    assignment = None
    if plan and (reason == "in_progress" or reason == "unfinished"):
        # Expose only scheduling metadata to other chats, even on a stale lease.
        step = next_step(plan)
        busy = reason == "in_progress"
        assignment = dict(
            worker=plan["worker"] if busy else None,
            started_at=plan["started_at"] if busy else None,
            version=plan["version"]["id"],
            target_branch=plan["version"]["target_branch"],
            current=bool(same_revision),
            action=plan["action"],
            next_action=step["next_action"],
            completed_roles=step["completed_roles"],
            pending_roles=step["pending_roles"],
        )
    return dict(
        checkpoint=last,
        assignment=assignment,
        claim_expires_at=claim[0] if leased else None,
        reason=reason,
        review_needed=bool(action),
        action=action,
    )


def interrupt(plan, role):
    """Record a terminal reviewer without inventing a report or charging a launch failure."""
    review = plan.get("passes", {})
    if (plan.get("finished") or role not in plan.get("issued", ())
            or role in review.get("results", {})):
        raise ValueError("expected an issued reviewer without an accepted report")
    stopped = plan.setdefault("stopped", [])
    if role not in stopped:
        stopped.append(role)
        charge_first(plan, role)
        counts = review.setdefault("interruptions", {})
        counts[role] = counts.get(role, 0) + 1
        if role_of(role) == "threads" and not plan.get("threads_counted"):
            plan["threads_counted"] = True
            failures = review.setdefault("thread_failures", {})
            for tid in review["thread_ids"]:
                failures[tid] = failures.get(tid, 0) + 1
        if review.get("partial"):
            review["note_due"] = bool(next_step(plan)["pending_roles"])


def waived(plan):
    """Which missing reports can this review finish without?"""
    review = plan.get("passes", {})
    missing = set(review.get("required", ())) - review.get("results", {}).keys()
    running = set(plan.get("issued", ())) - set(plan.get("stopped", ()))
    stopped = review.get("interruptions", {}).keys() - running
    skipped = set()
    first = first_slots(missing)
    if first and not first & running:
        if review.get("first_rounds", 0) >= FIRST_LIMIT:
            skipped.update(first)
        elif first_ready(review):
            # A requested replica retains its own first-round retry budget.
            skipped.update(first & stopped & FIRST)

    threads = {s for s in missing if role_of(s) == "threads"}
    for slot in missing - running - first - threads:
        # Only a previously reviewed series may defer a failed update to the next push.
        if exhausted(review, slot) or (
            slot in stopped and review.get("series_base") and not threads
            and "threads" in review["results"]
        ):
            skipped.add(slot)

    if missing - skipped == threads:
        skipped.update(s for s in threads - running if exhausted(review, s))
    return skipped


def next_step(plan):
    """Decide dispatch, retries and final coverage from the same journal evidence."""
    passes = plan.get("passes") or {}
    completed = list(passes.get("results", {}))
    skipped = waived(plan)
    missing = [role for role in passes.get("required", ()) if role not in completed]
    pending = [role for role in missing if role not in skipped]
    ready = []
    if plan.get("finished"):
        action = "stop"
    elif plan["action"] != "follow_up" and "passes" not in plan:
        action = "plan_passes"
    elif not pending:
        action = "reconcile"
    else:
        step = batch(pending)
        stopped = plan.get("stopped", ())
        waiting = [r for r in step if r not in stopped]
        if not waiting:
            action = "stop"
        elif any(r in plan.get("issued", ()) for r in waiting):
            action = "wait"
        else:
            action, ready = "dispatch", waiting
    if not plan.get("finished") and passes and plan["action"] != "follow_up":
        if plan.get("assessor"):
            action, ready = "wait", []
        elif action in ("reconcile", "stop") and candidates.unassessed(passes):
            action = "triage"
    return dict(next_action=action, completed_roles=completed, pending_roles=pending,
                ready_roles=ready, waived_roles=sorted(skipped),
                first_rounds=passes.get("first_rounds", 0),
                interruptions=passes.get("interruptions", {}))
