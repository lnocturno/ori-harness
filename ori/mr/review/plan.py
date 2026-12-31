"""Decide the MR action and the next reviewer round without I/O."""

from ori.mr.model import LINEAGE, older
from ori.mr.review import candidates
from ori.mr.review.revision import same_patch

FINISHED = ("clean", "findings", "partial")
FILE_INTERRUPTION_LIMIT = 6
THREAD_INTERRUPTION_LIMIT = 3


def budget_for(checkpoint, claim):
    """One MR budget. The pending claim supersedes the last committed checkpoint."""
    current = claim[1] if claim and not claim[1].get("finished") else checkpoint
    return (current or {}).get("budget", {})


def reset_budget(budget, now):
    return dict(files=0, threads={}, resets=[*budget.get("resets", []), now])


def exhausted_threads(budget):
    return {tid for tid, count in budget.get("threads", {}).items()
            if count >= THREAD_INTERRUPTION_LIMIT}


def thread_reports(review):
    return {s: report.get("thread_verdicts", {}) for s, report in
            (review.get("in_progress", {}) | review["results"]).items() if role_of(s) == "threads"}


def thread_scope(review, slot):
    """Check only the snapshots still missing from this reviewer's own journal."""
    done = thread_reports(review).get(slot, {})
    return [tid for tid in review["thread_ids"] if tid not in done]


def thread_triggers(plan, ids):
    passive = plan.get("passes", {}).get("passive_threads", ())
    return set(ids) - exhausted_threads(plan.get("budget", {})) - set(passive)


def file_retry(plan):
    review = plan["passes"]
    return not file_limit_reached(plan.get("budget", {})) and any(
        role_of(s) != "threads" and s not in review["results"] for s in review["required"]
    )


def file_limit_reached(budget):
    return budget.get("files", 0) >= FILE_INTERRUPTION_LIMIT


def terminal_threads(item, budget, unverified):
    """Any open reviewer discussion with credit can bring the others into a later round."""
    if not unverified or not file_limit_reached(budget):
        return set()
    if item.get("threads_syncing") or item["missing_agent_threads"]:
        return set()
    opened = {d["id"] for d in item["discussions"]
              if d["agent_created"] and d["status"] == "open"}
    if opened - exhausted_threads(budget):
        return set()
    return opened & unverified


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


def classify(item, last, claim, *, review_existing, include_own, user_id, now):
    version = item["version"]
    plan = claim[1] if claim else None
    same_revision = plan and same_patch(plan, item)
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
    elif not same_patch(last, item):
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
            current=bool(plan["version"] == version or (same_revision and not busy)),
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
        budget = plan.setdefault("budget", {})
        counts = review.setdefault("interruptions", {})
        counts[role] = counts.get(role, 0) + 1
        if role_of(role) == "threads":
            counted = plan.setdefault("threads_counted", [])
            failures = budget.setdefault("threads", {})
            for tid in thread_scope(review, role):
                if tid not in counted:
                    failures[tid] = min(THREAD_INTERRUPTION_LIMIT, failures.get(tid, 0) + 1)
                    counted.append(tid)
        elif not plan.get("file_interrupted"):
            plan["file_interrupted"] = True
            budget["files"] = min(FILE_INTERRUPTION_LIMIT, budget.get("files", 0) + 1)
        if review.get("partial"):
            review["note_due"] = bool(next_step(plan)["pending_roles"])


def waived(plan):
    """Which missing reports can this review finish without?"""
    review = plan.get("passes", {})
    # An interruption at the limit cannot waive still-running peers.
    active = set(plan.get("issued", ())) - set(plan.get("stopped", ()))
    missing = set(review.get("required", ())) - active - review.get("results", {}).keys()
    threads = {slot for slot in missing if role_of(slot) == "threads"}
    skipped = missing - threads if file_limit_reached(plan.get("budget", {})) else set()
    outstanding = {s: thread_scope(review, s) for s in threads}
    missing_ids = {tid for ids in outstanding.values() for tid in ids}
    triggers = thread_triggers(plan, missing_ids) if missing_ids else set()
    if triggers or (missing_ids and file_retry(plan)):
        skipped.update(s for s, ids in outstanding.items() if not ids)
    else:
        skipped.update(threads)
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
        waiting = [r for r in pending if r not in plan.get("stopped", ())]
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
                file_interruptions=plan.get("budget", {}).get("files", 0),
                interruptions=passes.get("interruptions", {}))
