"""Decide the MR action and the next reviewer round without I/O."""

from ori.mr.model import LINEAGE, older


def can_review_incrementally(last, item):
    if not last or last["kind"] != "reviewed":
        return False
    current, previous = item["version"], last["version"]
    return (current["id"] != previous["id"] and not older(item, last)
            and all(current[key] == previous[key] for key in LINEAGE))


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
        and not item["outstanding_agent_threads"]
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
    elif reason == "changed" and can_review_incrementally(last, item):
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


def interrupt_first_round(plan, role):
    """Keep the interruption on this claim so the next claim retries the missing pass."""
    if (role not in ("code", "kernel") or role not in plan.get("issued", ())
            or set(plan["passes"]["results"]) != {"code", "tests", "kernel"} - {role}):
        raise ValueError("expected one interrupted production reviewer and both other reports")
    plan["interrupted"] = role


def next_step(plan, *, recording=False):
    """Only ready_roles can run now. The series reviewer follows round one."""
    passes = plan.get("passes") or {}
    completed = list(passes.get("results", {}))
    pending = [role for role in passes.get("required", ()) if role not in completed]
    ready = []
    if plan.get("finished"):
        action = "stop"
    elif plan["action"] != "follow_up" and "passes" not in plan:
        action = "plan_passes"
    elif "interrupted" in plan:
        if "series" in pending:
            action, ready = "dispatch", ["series"]
        else:
            action = "stop"
    elif recording and any(role != "series" for role in pending):
        # A returned receipt does not imply its parallel siblings need a restart.
        action = "wait"
    elif pending:
        action = "dispatch"
        ready = [role for role in pending if role != "series"] or pending
    else:
        action = "reconcile"
    return dict(next_action=action, completed_roles=completed, pending_roles=pending,
                ready_roles=ready)
