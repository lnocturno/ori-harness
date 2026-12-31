"""Show personal work and monitored reviews from the same observation."""

import json
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from functools import partial

import ori.mr.inventory as inventory
import ori.mr.state as mr_journal
from ori.common.git import CheckBlocked, CheckError
from ori.common.output import print_result
from ori.mr import activity, chats, stacks
from ori.mr.dispatcher import jobs, plan, queue
from ori.mr.review import plan as review_plan
from ori.mr.review.passes import (
    follow_up,
    incomplete_roles,
    thread_checks,
    with_closures,
    with_rechecks,
)
from ori.mr.review.revision import same_patch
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
              history=(), queued=None, work=None, published=None, reviews=False):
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
                  started_at=None, roles=[], file_interruptions=0, interruptions={}, action=None,
                  thread_checks=None, threads_syncing=item.get("threads_syncing", False))
    if published or "error" in item:
        approved = None
    else:
        progress(item, state, review, attempts, reviews=reviews)
    return dict(
        iid=item["iid"], reference=reference,
        title=item["title"], web_url=item["web_url"], author=item["author"], mine=mine,
        draft=item["draft"], version=version, reviewed_version=reviewed,
        published_head=published["sha"] if published else None,
        review=review, approval=dict(approved=approved, open=other),
        rounds=state.reviewed_revisions(item["iid"]),
    )


def thread_check_state(item, review, budget):
    """Summarize discussion coverage once across all reviewer slots."""
    checks = review["thread_checks"]
    if not review.get("current", True) or not checks["total"]:
        return None
    slots = [r for r in review["roles"] if review_plan.role_of(r["role"]) == "threads"]
    if any(r["running"] for r in slots):
        return "running"
    if checks["verified"] == checks["total"]:
        return "complete"
    if review["state"] == "partial":
        if review_plan.terminal_threads(item, budget, set(checks["exhausted"])):
            return "failed"
    elif any(not r["complete"] and not r["waived"] for r in slots):
        return "pending"
    return "partial"


def progress(item, state, review, attempts, *, reviews):
    """Include accepted reports across attempts, even for a manually acquired claim."""
    assignment = item["assignment"]
    checkpoint = item["checkpoint"]
    last = attempts[-1] if attempts else {}
    review["action"] = item["action"]
    plan = None
    passes = {}
    claim = state.current_claim(item["iid"])
    budget = review_plan.budget_for(checkpoint, claim)
    if assignment:
        plan = claim[1]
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
            and same_patch(checkpoint, item)):
        if review["action"] == "follow_up":
            passes = follow_up(checkpoint["passes"], passes)
        elif item["reason"] in ("reviewed", "syncing"):
            passes = checkpoint["passes"]
    if plan and passes:
        passes = with_rechecks(passes, plan.get("rechecked", {}))
    if review["state"] in ("running", "pending") and not review["step"]:
        review["step"] = review_step(review["action"], plan)
    if item.get("missing_agent_threads") and review["state"] in ("waiting", "pending"):
        review["error_detail"] = missing_reason(item["missing_agent_threads"])
    interruptions = passes.get("interruptions", {})
    review["interruptions"] = interruptions
    review["file_interruptions"] = budget.get("files", 0)
    passes = with_closures(passes, item)
    open_ids = {d["id"] for d in item["discussions"] if d["status"] == "open"}
    seen = passes.get("thread_seen", {})
    changed = {d["id"] for d in item["discussions"] if d["id"] in seen
               and d.get("observed_snapshot") != seen[d["id"]]}
    if item["reason"] == "threads_changed":
        changed.update(item["changed_agent_threads"])
    checks = review["thread_checks"] = thread_checks(passes, open_ids, budget, changed)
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
    waived = review_plan.waived(dict(plan or {}, passes=passes, budget=budget))
    issued = set((plan or {}).get("issued", ())) - set((plan or {}).get("stopped", ()))
    for role in passes.get("required", ()):
        discussion = review_plan.role_of(role) == "threads"
        complete = role in passes["results"] or (discussion and checks["total"] > 0
                                                  and checks["verified"] == checks["total"]
                                                  and role not in issued)
        running = (not complete and review["state"] == "running"
                   and role in last.get("running_roles", ()))
        interrupted = not (complete or running or role in issued) and (
            role in interruptions or outcomes.get(role, "idle") != "idle")
        unverified = discussion and (review["state"] == "partial" or role in waived)
        started = passes.get("issued_at", {}).get(role)
        if not (complete or running or interrupted or role in issued):
            started = None
        review["roles"].append(dict(role=role, complete=complete, running=running,
                                    interrupted=interrupted, waived=role in waived,
                                    partial=role in gaps and (complete or unverified),
                                    issued_at=started, recorded_at=recorded.get(role)))
    if reviews:
        checks["state"] = thread_check_state(item, review, budget)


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


@dataclass(frozen=True)
class View:
    reviews: bool
    iid: int | None = None
    history: bool = False
    chat_refs: bool = False

    def requests(self, data):
        if self.reviews:
            return [r for r in data["requests"] if not r["draft"]]
        return [r for r in data["requests"] if r["author"]["id"] == data["user_id"]]


def busy(error):
    code = getattr(error, "sqlite_errorcode", 0) & 0xff
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def inventory_only(view, results):
    """Offer the observed list without guessing review, CI or author work from it."""
    projects = []
    for name, result, error in results:
        group = dict(name=name, merge_requests=[], inventory_error=error,
                     errors=[error] if error else [])
        projects.append(group)
        if not result:
            continue
        _, binding, data = result
        user = data["user_id"]
        group.update(forge=binding.forge, account=user, **inventory.age(data))
        for item in view.requests(data):
            if view.iid and item["iid"] != view.iid:
                continue
            row = {k: item[k] for k in ("iid", "reference", "title", "author", "web_url", "draft")}
            row.update(mine=item["author"]["id"] == user, version=item.get("version"),
                       created_at=timestamp(item.get("created_at")))
            group["merge_requests"].append(row)
    return dict(status="INCOMPLETE", inventory_only=True, projects=projects,
                reviews=view.reviews, observed_at=int(time.time()))


def fill(group, state, data, entry, project, view, links, ledger=None, *, stopped=None, active=()):
    rows = []
    clocks = activity.wait_clocks(ledger, project.name)
    visible = view.requests(data)
    waiting, history = activity.project(ledger, project.name, state, "review", stopped)
    if not view.reviews:
        data = dict(data, requests=visible)
    reviews, groups, _ = plan.candidates(project.name, entry, project, data, state,
                                         ledger=ledger, errors=group["errors"])
    workflow = list(queue.workflow(ledger, reviews, groups, active=active))
    review_jobs = {w.job.iid: w for w in workflow if w.job.kind == "review"}
    if not view.reviews:
        planned = {iid: w for w in workflow if w.job.kind == "autofix" for iid, *_ in w.job.targets}
    fixes, attempts_by_member = activity.project(ledger, project.name, state, "autofix",
                                                stopped)
    for item in visible:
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
                        published=published, reviews=view.reviews)
        activity.apply_wait_clock(clocks, review_jobs.get(iid), iid, row["review"])
        row["created_at"] = timestamp(item.get("created_at"))
        if view.reviews:
            if view.history:
                row["history"] = history[iid]
                row["head_changes"] = activity.head_changes(history[iid])
            rows.append(row)
            continue
        row.update(target_tip=item.get("target_tip"), ci=None if published else item.get("ci"),
                   synthetic_ci=None if published else item.get("synthetic_ci"))
        chat = links.get(iid)
        row["chat_url"] = chat.url if chat else None
        if view.chat_refs:
            row["chat"] = chat
        row["autofix"] = activity.autofix(row, fixes, attempts_by_member, planned.get(iid))
        selected = (state.scope, iid) in entry.autofix_requests
        row["autofix"].update(selected=selected, enabled=selected and entry.autofix)
        activity.apply_wait_clock(clocks, planned.get(iid), iid, row["autofix"])
        if view.history:
            row["history"] = attempts_by_member[iid]
        rows.append(row)
    if view.reviews:
        rows.sort(key=review_order)
    else:
        refresh = not plan.polls(entry) and group["stale"]
        group["refresh_required"] = refresh
        rows = stacks.stack(rows, order=partial(order_requests, refresh=refresh))
    if view.iid:
        rows = [r for r in rows if r["iid"] == view.iid]
        if not rows and not group["errors"]:
            group["errors"].append(f"{view.iid} is not in this open request view")
    group["merge_requests"] = rows


def query(view, *, project=None, watch=False, refresh=False, allow_inventory_only=False):
    """Read one status snapshot. Watching without refresh stays entirely local."""
    if view.iid is not None and (not project or view.iid < 1):
        raise CheckError("a positive request number requires --project NAME")
    entries = inventory.registered(project)
    if view.reviews:
        entries = {name: entry for name, entry in entries.items() if entry.reviews}
        if project and not entries:
            raise CheckError(f"{project} is not monitored")
    results = list(inventory.collect(entries, refresh=refresh, required=bool(project),
                                     queue=view.reviews, local=watch and not refresh))
    groups = []
    # A browser can retry locally while displaying the inventory it already loaded.
    options = {"timeout": 0.15} if allow_inventory_only else {}
    try:
        with activity.reader(**options) as ledger:
            active_workers, stopped, authors = activity.reservations(ledger)
            if view.reviews:
                latest = activity.last_round(ledger)
            for name, result, error in results:
                entry = entries[name]
                group = dict(name=name, review=entry.review, autofix=entry.autofix,
                             merge_requests=[],
                             errors=[error] if error else [])
                if allow_inventory_only:
                    # fill() can append request-specific diagnostics to errors.
                    group["inventory_error"] = error
                groups.append(group)
                if result:
                    _, binding, data = result
                    group.update(forge=binding.forge, account=data["user_id"],
                                 kernel_review=binding.kernel_review,
                                 report_language=binding.chat_language,
                                 review_language=binding.review_language, **inventory.age(data))
                    try:
                        with mr_journal.reader(name, **options) as db:
                            state = mr_journal.ReviewJournal(db, data["scope"])
                            links = {} if view.reviews else chats.links(db, state.scope)
                            fill(group, state, data, entry, binding, view, links, ledger,
                                 stopped=stopped, active=authors[state.scope])
                    except (CheckError, sqlite3.Error, OSError, json.JSONDecodeError) as exc:
                        if allow_inventory_only and busy(exc):
                            return inventory_only(view, results)
                        group["errors"].append(f"cannot read project journal: {exc}")
    except sqlite3.Error as error:
        if allow_inventory_only and busy(error):
            return inventory_only(view, results)
        raise CheckBlocked(f"cannot read MR state: {error}") from error
    incomplete = any(group["errors"] for group in groups)
    result = dict(status="INCOMPLETE" if incomplete else "PASS", projects=groups,
                  reviews=view.reviews, watch=watch, detail=view.iid,
                  observed_at=int(time.time()))
    if view.reviews:
        finished = [jobs.stopped_at(turns) for _, turns in stopped.values()]
        result.update(last_round=latest, active_workers=active_workers,
                      finished_workers=len(finished), limits=queue.limits(),
                      oldest_finished_at=min(finished, default=None))
    return result


def status(args):
    view = View(args.reviews, args.iid, history=args.iid is not None, chat_refs=not args.json)
    return query(view, project=args.project, watch=args.watch, refresh=args.refresh)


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
