"""Show personal work and monitored reviews from the same observation."""

import json
import sqlite3
import sys
import time
from datetime import datetime
from functools import partial

import ori.mr.inventory as inventory
import ori.mr.state as mr_journal
from ori.common.git import CheckBlocked, CheckError
from ori.common.output import print_result
from ori.mr import activity, chats, stacks
from ori.mr.dispatcher import jobs, plan, queue
from ori.mr.review import plan as review_plan
from ori.mr.review.passes import follow_up, incomplete_roles, thread_limit_reached, with_rechecks
from ori.mr.threads import agent_finding, missing_reason


def open_threads(item, user_id):
    agent = human = 0
    for thread in item["discussions"]:
        if thread["status"] != "open":
            continue
        if agent_finding(thread, user_id):
            agent += 1
        else:
            human += 1
    return agent, human


def review_step(action, plan):
    if plan and "passes" in plan:
        step = review_plan.next_step(plan)
        if plan.get("assessor") or step["next_action"] == "triage":
            return "triage"
        pending = step["pending_roles"]
        if not pending:
            return "reconcile"
        if {review_plan.role_of(s) for s in pending} == {"threads"}:
            return "threads"
    if action == "follow_up":
        return "follow_up"
    return "update" if action == "incremental_review" else "full"


def review_phase(item, enabled, last, queued, work):
    """Distinguish runnable work, dependencies and confirmed coverage."""
    reason = item["reason"]
    assignment = item["assignment"]
    result = last.get("result")
    observed = item.get("observed_since", {})
    if item["draft"]:
        return activity.phase()
    if not item["version"]:
        if item.get("target_tip"):
            return activity.phase("waiting", waiting_for="diff", since=observed.get("diff"))
        return activity.phase("error", last_error="missing_revision")
    if reason == "in_progress":
        if not assignment["current"]:
            # A new revision superseded an older claim that still holds the slot.
            since = observed.get("revision")
            if since is not None and since < assignment["started_at"]:
                since = None
            return activity.phase("waiting", waiting_for="release", since=since)
        worker = assignment["worker"] or ""
        if not last or not worker.startswith(f"dispatcher-{last['id']}@"):
            return activity.phase("running", since=assignment["started_at"])
        if result != "interrupted":
            return activity.phase("running", since=last["created"], last_error=last["reason"])
    elif reason == "syncing":
        since = int(item["checkpoint"].get("reviewed_at", 0)) or None
        return activity.phase("waiting", waiting_for="sync", since=since)
    elif reason == "reviewed":
        checkpoint = item["checkpoint"]
        since = int(checkpoint.get("reviewed_at", 0))
        if result == "completed":
            since = max(last["ended"] or 0, since)
        return activity.phase(checkpoint["completeness"], since=since or None)
    elif not enabled or not item["review_needed"]:
        return activity.phase()
    # A worker can stop before acquiring a lease or after releasing it.
    if result == "interrupted" and last["reconciled"] is None and reason != "missing_threads":
        return activity.phase("waiting", waiting_for="dispatcher", since=last["ended"],
                              last_error=last["reason"])
    if work and work.deferred:
        return activity.phase("waiting", waiting_for="autofix")
    if result in ("starting", "running"):
        return activity.phase("running", since=last["created"], step="start")
    if reason == "missing_threads":
        return activity.phase("waiting", waiting_for="discussion", last_error="missing_thread")
    if result == "interrupted":
        return activity.phase("pending", since=last["ended"], last_error=last["reason"])
    key = "discussions" if item["action"] == "follow_up" else "revision"
    since = observed.get(key)
    missing = item.get("missing_agent_threads") and item["action"] == "follow_up"
    return activity.phase("pending", since=queued["since"] if queued else since,
                          last_error="missing_thread" if missing else None)


def timestamp(date):
    return int(datetime.fromisoformat(date).timestamp()) if date else None


def summarize(state, item, entry, data, reference, approved, *,
              history=(), queued=None, work=None, published=None):
    user_id = data["user_id"]
    mine = item["author"]["id"] == user_id
    version = item.get("version")
    checkpoint = item.get("checkpoint")
    reviewed = checkpoint["version"] if checkpoint and checkpoint["kind"] == "reviewed" else None
    attempts = activity.current(history, version)
    findings = other = None
    if "error" in item:
        review = activity.phase("error", last_error=item["error"])
        reason = "error"
    elif published:
        review = activity.phase("waiting", waiting_for="sync", since=published["ended"])
        reason = "published"
    else:
        if not item.get("threads_syncing"):
            findings, other = open_threads(item, user_id)
        review = review_phase(item, plan.monitored(entry, mine),
                              attempts[-1] if attempts else {}, queued, work)
        reason = "interrupted" if review["waiting_for"] == "dispatcher" else item["reason"]
    outcome = None
    if review["state"] in ("complete", "partial"):
        outcome = review_plan.outcome(partial=review["state"] == "partial", opened=bool(findings))
    review.update(reason=reason, open=findings, outcome=outcome, attempts=len(history),
                  failed=sum(a["result"] == "interrupted" for a in history),
                  started_at=None, roles=[], file_rounds=0, interruptions={}, action=None,
                  thread_limit_reached=False, threads_syncing=item.get("threads_syncing", False))
    if published or "error" in item:
        approved = None
    else:
        progress(item, state, review, attempts)
    return dict(
        iid=item["iid"], reference=reference,
        title=item["title"], web_url=item["web_url"], author=item["author"], mine=mine,
        draft=item["draft"], version=version, reviewed_version=reviewed,
        published_head=published["sha"] if published else None,
        review=review, approval=dict(approved=approved, open=other),
        rounds=state.reviewed_revisions(item["iid"]),
    )


def progress(item, state, review, attempts):
    """Include accepted reports across attempts, even for a manually acquired claim."""
    assignment = item["assignment"]
    checkpoint = item["checkpoint"]
    last = attempts[-1] if attempts else {}
    review["action"] = item["action"]
    plan = None
    passes = {}
    if assignment:
        plan = state.current_claim(item["iid"])[1]
        passes = plan.get("passes", {})
        live = review["state"] == "running" and item["reason"] == "in_progress"
        review.update(action=assignment["action"], current=assignment["current"],
                      version=assignment["version"],
                      next_action=assignment["next_action"] if live else None,
                      expires_at=item["claim_expires_at"])
        if live or not assignment["current"]:
            review["started_at"] = assignment["started_at"]
        else:
            # Resuming inherits reports, never the previous owner's active tasks.
            plan = dict(plan, issued={}, stopped=[])
    if (checkpoint and checkpoint["passes"] and review.get("current", True)
            and checkpoint["version"] == item["version"]):
        if review["action"] == "follow_up":
            passes = follow_up(checkpoint["passes"], passes)
        elif item["reason"] in ("reviewed", "syncing"):
            passes = checkpoint["passes"]
    if plan and passes:
        passes = with_rechecks(passes, plan.get("rechecked", {}))
    if review["state"] in ("running", "pending") and not review["step"]:
        review["step"] = review_step(review["action"], plan)
    if (item.get("missing_agent_threads") and not item.get("threads_syncing")
            and review["state"] in ("waiting", "pending")):
        review["error_detail"] = missing_reason(item["missing_agent_threads"])
    interruptions = passes.get("interruptions", {})
    review["interruptions"] = interruptions
    review["file_rounds"] = passes.get("file_rounds", 0)
    open_ids = {d["id"] for d in item["discussions"] if d["status"] == "open"}
    if item["reason"] == "threads_changed":
        open_ids.difference_update(item["changed_agent_threads"])
    review["thread_limit_reached"] = thread_limit_reached(passes, open_ids)
    recorded = passes.get("recorded_at", {})
    outcomes = {}
    for attempt in reversed(attempts):
        if attempt["result"] == "completed":
            break
        if attempt["ended"] and attempt["ended"] < passes.get("planned_at", 0):
            break
        for role, outcome in attempt.get("role_outcomes", {}).items():
            outcomes.setdefault(role, outcome)
    gaps = incomplete_roles(passes) if passes else set()
    waived = review_plan.waived(dict(plan or {}, passes=passes))
    issued = set((plan or {}).get("issued", ())) - set((plan or {}).get("stopped", ()))
    for role in passes.get("required", ()):
        complete = role in passes["results"]
        running = (not complete and review["state"] == "running"
                   and role in last.get("running_roles", ()))
        interrupted = not (complete or running or role in issued) and (
            role in interruptions or outcomes.get(role, "idle") != "idle")
        unverified = (review_plan.role_of(role) == "threads" and not review["thread_limit_reached"]
                      and (review["state"] == "partial" or role in waived))
        started = passes.get("issued_at", {}).get(role)
        if not (complete or running or interrupted or role in issued):
            started = None
        review["roles"].append(dict(role=role, complete=complete, running=running,
                                    interrupted=interrupted, waived=role in waived,
                                    partial=role in gaps and (complete or unverified),
                                    issued_at=started, recorded_at=recorded.get(role)))


def action(row):
    """Offer one manual action. Automatic work and dependencies have their own cells."""
    review = row["review"]["state"]
    fix = row["autofix"]["state"]
    if row["draft"] or row.get("published_head") or row["review"].get("threads_syncing"):
        return None
    if row["approval"]["open"]:
        return "reply"
    if fix in ("prepared", "error") or review == "error":
        return "inspect"
    if fix in ("pending", "running", "waiting") or review in ("running", "waiting"):
        return None
    rebase = row["rebase"]["state"]
    if review == "partial" or rebase == "unknown":
        return "inspect"

    findings = review in ("complete", None) and row["review"]["open"]
    if rebase == "direct" or stacks.failed_ci(row) or findings:
        if row["autofix"]["result"] == "no_changes":
            return "inspect"
        return "rebase" if rebase == "direct" else "fix"
    if rebase == "inherited":
        return None
    if review is None:
        return "review" if row["review"]["action"] else None
    if review != "complete":
        return None

    head = row["ci"]
    if head and not head["current"]:
        return None
    for checks in (head, row["synthetic_ci"]):
        if checks and checks["state"] != "passed":
            return None if checks["state"] in ("pending", "running") else "inspect"
    if row["approval"]["approved"] is None:
        return "inspect"
    return "merge" if row["approval"]["approved"] else None


PRIORITY = ("reply", "inspect", "fix", "rebase", "review", "merge", "refresh", None)


def request_order(row):
    since = row["review"]["since"]
    return PRIORITY.index(row["action"]), row["draft"], since is None, since, -row["iid"]


def order_requests(rows, *, refresh=False):
    """Choose actions once the siblings know which rebases they inherit."""
    for row in rows:
        suggestion = action(row)
        row["action"] = "refresh" if refresh and suggestion else suggestion
    rows.sort(key=request_order)


def author(row):
    return row["author"].get("username") or str(row["author"]["id"])


def review_order(row):
    """Keep the same position while review stages and attempts change."""
    created = row["created_at"]
    return author(row).casefold(), created is None, created, row["iid"]


def fill(group, state, data, entry, project, args, links, ledger=None, *, stopped=None, active=()):
    rows = []
    clocks = activity.wait_clocks(ledger, project.name)
    user = data["user_id"]
    waiting, history = activity.project(ledger, project.name, state, "review", stopped)
    if not args.reviews:
        data = dict(data, requests=[r for r in data["requests"] if r["author"]["id"] == user])
    reviews, groups, _ = plan.candidates(project.name, entry, project, data, state,
                                         ledger=ledger, errors=group["errors"])
    workflow = list(queue.workflow(ledger, reviews, groups, active=active))
    review_jobs = {w.job.iid: w for w in workflow if w.job.kind == "review"}
    if not args.reviews:
        planned = {iid: w for w in workflow if w.job.kind == "autofix" for iid, *_ in w.job.targets}
    fixes, attempts_by_member = activity.project(ledger, project.name, state, "autofix",
                                                stopped)
    for item in data["requests"]:
        if args.reviews and item["draft"]:
            continue
        ref = item["reference"]
        for key in ("warning", "error"):
            if key in item:
                group["errors"].append(f"{ref} {item[key]}")
        iid, version = item["iid"], item.get("version")
        published = activity.unobserved_publication(
            attempts_by_member[iid], version, data.get("observed_at"))
        queued = waiting.get((iid, version["id"])) if version else None
        row = summarize(state, item, entry, data, ref, item.get("approved"),
                        history=history[iid], queued=queued, work=review_jobs.get(iid),
                        published=published)
        activity.apply_wait_clock(clocks, review_jobs.get(iid), iid, row["review"])
        row["created_at"] = timestamp(item.get("created_at"))
        if args.reviews:
            if args.iid:
                row["history"] = history[iid]
                row["head_changes"] = activity.head_changes(history[iid])
            rows.append(row)
            continue
        row.update(target_tip=item.get("target_tip"), ci=None if published else item.get("ci"),
                   synthetic_ci=None if published else item.get("synthetic_ci"))
        chat = links.get(iid)
        row["chat_url"] = chat.url if chat else None
        if not args.json:
            row["chat"] = chat
        row["autofix"] = activity.autofix(row, fixes, attempts_by_member, planned.get(iid))
        selected = (state.scope, iid) in entry.autofix_requests
        row["autofix"].update(selected=selected, enabled=selected and entry.autofix)
        activity.apply_wait_clock(clocks, planned.get(iid), iid, row["autofix"])
        if args.iid:
            row["history"] = attempts_by_member[iid]
        rows.append(row)
    if args.reviews:
        rows.sort(key=review_order)
    else:
        refresh = not entry.reviews and not entry.autofix and group["stale"]
        group["refresh_required"] = refresh
        rows = stacks.stack(rows, order=partial(order_requests, refresh=refresh))
    if args.iid:
        rows = [r for r in rows if r["iid"] == args.iid]
        if not rows and not group["errors"]:
            group["errors"].append(f"{args.iid} is not in this open request view")
    group["merge_requests"] = rows


def status(args):
    if args.iid is not None and (not args.project or args.iid < 1):
        raise CheckError("a positive request number requires --project NAME")
    entries = inventory.registered(args.project)
    if args.reviews:
        entries = {name: entry for name, entry in entries.items() if entry.reviews}
        if args.project and not entries:
            raise CheckError(f"{args.project} is not monitored")
    results = list(inventory.collect(entries, refresh=args.refresh, required=bool(args.project),
                                     queue=args.reviews, local=args.watch and not args.refresh))
    groups = []
    try:
        with activity.reader() as ledger:
            active_workers, stopped, authors = activity.reservations(ledger)
            if args.reviews:
                latest = activity.last_round(ledger)
            for name, result, error in results:
                entry = entries[name]
                group = dict(name=name, review=entry.review, autofix=entry.autofix,
                             merge_requests=[],
                             errors=[error] if error else [])
                groups.append(group)
                if result:
                    _, project, data = result
                    group.update(forge=project.forge, account=data["user_id"],
                                 kernel_review=project.kernel_review,
                                 report_language=project.chat_language,
                                 review_language=project.review_language, **inventory.age(data))
                    try:
                        with mr_journal.reader(name) as db:
                            state = mr_journal.ReviewJournal(db, data["scope"])
                            links = {} if args.reviews else chats.links(db, state.scope)
                            fill(group, state, data, entry, project, args, links, ledger,
                                 stopped=stopped, active=authors[state.scope])
                    except (CheckError, sqlite3.Error, OSError, json.JSONDecodeError) as exc:
                        group["errors"].append(f"cannot read project journal: {exc}")
    except sqlite3.Error as error:
        raise CheckBlocked(f"cannot read MR state: {error}") from error
    incomplete = any(group["errors"] for group in groups)
    result = dict(status="INCOMPLETE" if incomplete else "PASS", projects=groups,
                  reviews=args.reviews, watch=args.watch, detail=args.iid,
                  observed_at=int(time.time()))
    if args.reviews:
        finished = [jobs.stopped_at(turns) for _, turns in stopped.values()]
        result.update(last_round=latest, active_workers=active_workers,
                      finished_workers=len(finished), limits=queue.limits(),
                      oldest_finished_at=min(finished, default=None))
    return result


def show(args):
    from ori.cli import execute

    try:
        while True:
            result = execute(args)
            code = {"PASS": 0, "FAIL": 1}.get(result["status"], 2)
            if args.json:
                print(json.dumps(result, sort_keys=True), flush=True)
            elif result["status"] in ("PASS", "INCOMPLETE"):
                args.display(result)
            else:
                print_result(result)
            if not args.watch or result["status"] in ("FAIL", "BLOCKED"):
                return code
            args.refresh = False
            sys.stdout.flush()
            time.sleep(5)
    except KeyboardInterrupt:
        return 0
