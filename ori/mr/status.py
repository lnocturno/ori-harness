"""Show personal work and monitored reviews from the same observation."""

import json
import sqlite3
import sys
import time
from datetime import datetime

import ori.mr.inventory as inventory
import ori.mr.state as mr_journal
from ori.common.git import CheckBlocked, CheckError
from ori.common.output import print_result
from ori.mr import activity, chats, stacks
from ori.mr.dispatcher import plan, queue
from ori.mr.observations import needs_rebase
from ori.mr.review import plan as review_plan
from ori.mr.review.passes import incomplete_roles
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


def agent_state(item, enabled, opened):
    """Coverage and outstanding discussions are independent."""
    reason = item["reason"]
    assignment = item["assignment"]
    observed = item.get("observed_since", {})
    since = observed.get("revision")
    if item["draft"]:
        return "draft", since
    if not item["version"]:
        return "unknown", since
    if reason == "in_progress":
        if not assignment["current"]:
            return "waiting", since
        return "running", assignment["started_at"]
    if reason in ("syncing", "reviewed"):
        checkpoint = item["checkpoint"]
        state = "syncing" if reason == "syncing" else review_plan.outcome(
            partial=checkpoint["completeness"] == "partial", opened=bool(opened),
        )
        return state, int(checkpoint.get("reviewed_at", 0)) or None
    if not enabled or not item["review_needed"]:
        return "disabled", since
    if item["action"] == "follow_up":
        since = observed.get("discussions")
    if item.get("missing_agent_threads") and item["action"] == "follow_up":
        return "retry", since
    return "queued", since


def timestamp(date):
    return int(datetime.fromisoformat(date).timestamp()) if date else None


def summarize(state, item, entry, data, reference, approved):
    user_id = data["user_id"]
    mine = item["author"]["id"] == user_id
    agent, human = open_threads(item, user_id)
    enabled = plan.monitored(entry, mine)
    phase, since = agent_state(item, enabled, agent)
    last = item["checkpoint"]
    reviewed = last["version"] if last and last["kind"] == "reviewed" else None
    return dict(
        iid=item["iid"], reference=reference,
        title=item["title"], web_url=item["web_url"], author=item["author"], mine=mine,
        draft=item["draft"], version=item["version"], reviewed_version=reviewed,
        review=dict(state=phase, stage=None, open=agent, since=since, reason=item["reason"]),
        approval=dict(approved=approved, open=human),
        rounds=state.reviewed_revisions(item["iid"]),
    )


def review_stage(action, plan):
    if plan and "passes" in plan:
        pending = review_plan.next_step(plan)["pending_roles"]
        if not pending:
            return "reconcile"
        if pending == ["threads"]:
            return "threads"
        if "series" in review_plan.batch(pending):
            return "series"
    if action == "follow_up":
        return "follow_up"
    return "series" if action == "incremental_review" else "full"


def progress(item, state, row, history, waiting, work):
    """Report the claim, even when it was taken manually or the dispatcher is between rounds."""
    agent = row["review"]
    attempts = activity.current(history, row["version"])
    assignment = item.get("assignment")
    checkpoint = item.get("checkpoint")
    last = attempts[-1] if attempts else {}
    agent.update(attempts=len(history), failed=sum(a["result"] == "interrupted" for a in history),
                 last_error=activity.failure(attempts),
                 started_at=None, roles=[], previous_roles=[], action=item.get("action"))
    if row.get("published_head"):
        agent.update(state="syncing", reason="published", since=None, action=None,
                     open=None, last_error=None, interruptions={})
        return
    plan = None
    passes = {}
    if assignment:
        plan = state.current_claim(item["iid"])[1]
        passes = plan.get("passes", {})
        agent.update(action=assignment["action"], started_at=assignment["started_at"],
                     current=assignment["current"], version=assignment["version"],
                     next_action=assignment["next_action"], expires_at=item["claim_expires_at"])
        if (assignment["current"] and last.get("result") == "interrupted"
                and (assignment["worker"] or "").startswith(f"dispatcher-{last['id']}@")):
            # A stopped worker may still hold its lease until the next round.
            agent.update(state="retry", started_at=None)
        if not assignment["current"]:
            agent.update(stage="releasing")
        elif agent["state"] != "running":
            # A resumed claim inherits reports, never the previous owner's active tasks.
            plan = dict(plan, issued={}, stopped=[])
    if checkpoint and agent.get("current", True):
        if agent["action"] == "incremental_review":
            agent["previous_roles"] = mr_journal.full_review_roles(checkpoint)
        elif ((agent["action"] == "follow_up" and not passes)
              or agent["state"] in (*review_plan.FINISHED, "syncing")):
            passes = checkpoint["passes"] or {}
            agent["previous_roles"] = checkpoint.get("full_review_roles", [])
    interruptions = passes.get("interruptions", {})
    agent["interruptions"] = interruptions
    agent["first_rounds"] = passes.get("first_rounds", 0)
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
    for role in passes.get("required", ()):
        complete = role in passes["results"]
        running = (not complete and agent["state"] == "running"
                   and role in last.get("running_roles", ()))
        interrupted = not (complete or running) and (
            role in interruptions or outcomes.get(role, "idle") != "idle")
        agent["roles"].append(dict(role=role, complete=complete, running=running,
                                   limit=review_plan.attempt_limit(role, passes),
                                   interrupted=interrupted, waived=role in waived,
                                   partial=complete and role in gaps,
                                   issued_at=passes.get("issued_at", {}).get(role),
                                   recorded_at=recorded.get(role)))
    if agent["state"] in ("queued", "running", "retry"):
        agent["stage"] = review_stage(agent["action"], plan)
    if agent["state"] == "running":
        if agent["stage"] in ("series", "threads", "reconcile"):
            agent["since"] = max([agent["started_at"], *recorded.values()])
    elif agent["state"] in ("queued", "retry"):
        if item.get("missing_agent_threads") and not agent["last_error"]:
            agent["last_error"] = "missing_thread"
            agent["error_detail"] = missing_reason(item["missing_agent_threads"])
        if work and work.deferred:
            agent.update(state="waiting", stage="autofix",
                         since=item.get("observed_since", {}).get("dependency"))
        elif last.get("result") in ("starting", "running"):
            agent.update(state="running", stage="starting", since=last["created"])
        elif last.get("result") == "interrupted":
            agent.update(state="retry", since=last["ended"])
            if (interruptions.get("threads") and agent["stage"] == "series"
                    and "threads" not in passes["results"]):
                agent["stage"] = "threads"
        elif waiting and agent["since"] is None:
            agent["since"] = waiting["since"]
    elif agent["state"] in review_plan.FINISHED and last.get("result") == "completed":
        agent["since"] = max(last["ended"] or 0, agent["since"] or 0) or None


def next_step(row):
    """Show one next step while retaining all blockers in their own columns."""
    agent = row["review"]["state"]
    fix = row["autofix"]["state"]
    if row["draft"]:
        return "draft"
    if row.get("published_head"):
        return "await_review"
    if row["approval"]["open"]:
        return "reply"
    if fix in ("prepared", "interrupted") or agent in ("unknown", "error"):
        return "inspect"
    if fix in ("running", "starting"):
        return "rebasing" if row["needs_rebase"] else "fixing"
    if agent == "running":
        return "reviewing"
    if agent == "waiting" and row["review"]["stage"] == "autofix":
        return "await_fix"
    if fix == "wait_review":
        return "await_review"
    if fix in ("pending", "retry", "wait_parent"):
        return "await_fix"
    if agent == "partial" or row["needs_rebase"] is None:
        return "inspect"

    # No automatic repair is outstanding. Stale head checks cannot demand a fix.
    findings = agent == "findings" or (agent in ("clean", "disabled") and row["review"]["open"])
    if row["needs_rebase"] or stacks.failed_ci(row) or findings:
        if fix == "no_changes":
            return "inspect"
        return "rebase" if row["needs_rebase"] else "fix"
    if agent == "disabled":
        return "manual_review"
    if agent != "clean":
        return "await_review"

    head, merge = row["ci"], row["synthetic_ci"]
    if head and not head["current"]:
        return "await_ci"
    for checks in (head, merge):
        if checks and checks["state"] != "passed":
            return "await_ci" if checks["state"] in ("pending", "running") else "inspect"
    if row["approval"]["approved"] is None:
        return "inspect"
    return "merge" if row["approval"]["approved"] else "await_approval"


PRIORITY = (
    "reply", "inspect", "fix", "rebase", "manual_review",
    "merge",
    "reviewing", "fixing", "rebasing",
    "await_review", "await_fix", "await_ci", "await_approval",
    "draft",
)


def request_order(row):
    since = row["review"]["since"]
    return PRIORITY.index(row["next"]), since is None, since, -row["iid"]


def author(row):
    return row["author"].get("username") or str(row["author"]["id"])


def review_order(row):
    """Keep the same position while review stages and attempts change."""
    created = row["created_at"]
    return author(row).casefold(), created is None, created, row["iid"]


def fill(group, state, data, entry, project, args, links, ledger=None):
    rows = []
    user = data["user_id"]
    waiting, history = activity.project(ledger, state, "review")
    if not args.reviews:
        data = dict(data, requests=[r for r in data["requests"] if r["author"]["id"] == user])
    reviews, groups, _ = plan.candidates(project.name, entry, project, data, state,
                                         errors=group["errors"])
    active = activity.active_autofixes(ledger, state.scope)
    workflow = list(queue.workflow(ledger, reviews, groups, active=active))
    review_jobs = {w.job.iid: w for w in workflow if w.job.kind == "review"}
    if not args.reviews:
        planned = {iid: w for w in workflow if w.job.kind == "autofix" for iid, *_ in w.job.targets}
    fixes, attempts_by_member = activity.project(ledger, state, "autofix")
    for item in data["requests"]:
        own = item["author"]["id"] == user
        if args.reviews and item["draft"]:
            continue
        ref = item["reference"]
        if item.get("warning"):
            group["errors"].append(f"{ref} {item['warning']}")
        if "error" in item:
            group["errors"].append(f"{ref} {item['error']}")
            since = item.get("observed_since", {}).get("revision")
            row = dict(item, mine=own, version=None, reviewed_version=None,
                       rounds=state.reviewed_revisions(item["iid"]),
                       review=dict(state="error", open=None, since=since,
                                  stage=None, reason="error"),
                       approval=dict(approved=None, open=None))
        else:
            row = summarize(state, item, entry, data, ref, item["approved"])
        row["created_at"] = timestamp(item.get("created_at"))
        iid, version = row["iid"], row["version"]
        published = activity.unobserved_publication(
            attempts_by_member[iid], version, data.get("observed_at"))
        if published:
            row.update(published_head=published, approval=dict(approved=None, open=None))
        queued = waiting.get((iid, version["id"])) if version else None
        progress(item, state, row, history[iid], queued, review_jobs.get(iid))
        if args.reviews:
            if args.iid:
                row["history"] = history[iid]
            rows.append(row)
            continue
        target = item.get("target_tip")
        row.update(target_tip=target, needs_rebase=needs_rebase(version, target),
                   ci=item.get("ci"), synthetic_ci=item.get("synthetic_ci"))
        if published:
            row.update(needs_rebase=None, ci=None, synthetic_ci=None)
        chat = links.get((data["scope"], iid))
        row["chat_url"] = chat.url if chat else None
        if not args.json:
            row["chat"] = chat
        row["autofix"] = activity.autofix(row, fixes, attempts_by_member, planned.get(iid))
        row["next"] = next_step(row)
        if args.iid:
            row["history"] = attempts_by_member[iid]
        rows.append(row)
    if args.reviews:
        rows.sort(key=review_order)
    else:
        rows = stacks.stack(sorted(rows, key=request_order))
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
    links = {} if args.reviews else chats.links()
    groups = []
    try:
        with mr_journal.reader() as db, activity.reader() as ledger:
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
                    state = mr_journal.ReviewJournal(db, data["scope"])
                    fill(group, state, data, entry, project, args, links, ledger)
    except sqlite3.Error as error:
        raise CheckBlocked(f"cannot read MR state: {error}") from error
    incomplete = any(group["errors"] for group in groups)
    result = dict(status="INCOMPLETE" if incomplete else "PASS", projects=groups,
                  reviews=args.reviews, watch=args.watch, detail=args.iid,
                  observed_at=int(time.time()))
    if args.reviews:
        result.update(last_round=latest, limits=queue.limits())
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
