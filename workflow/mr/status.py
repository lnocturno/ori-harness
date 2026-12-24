"""Read personal merge requests and maintainer queues across registered projects."""

import sqlite3
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import project_registry
from git_ops import CheckBlocked, CheckError

import mr.forge.bind as mr_forge
import mr.state as mr_journal
from mr.review.messages import signed_finding
from mr.review.session import Review

ERRORS = (CheckBlocked, CheckError, OSError, ValueError, KeyError, sqlite3.Error,
          subprocess.SubprocessError)


def open_threads(item, user_id):
    agent = human = 0
    for thread in item["discussions"]:
        if thread["status"] != "open":
            continue
        root = thread["notes"][0]
        if (root["author"]["id"] == user_id
                and (thread.get("agent_created") or signed_finding(root["body"]))):
            agent += 1
        else:
            human += 1
    return agent, human


def agent_state(item, count, enabled):
    """The queue can finish reviewing code while leaving findings for the author."""
    reason = item["reason"]
    assignment = item["assignment"]
    if item["draft"]:
        return "draft", None
    if not item["version"]:
        return "unknown", None
    if reason == "in_progress" and assignment["current"]:
        return "reviewing", assignment["started_at"]
    if item["missing_agent_threads"]:
        return "blocked", None
    if reason in ("reviewed", "completion_pending") and count:
        return "findings", None
    if reason == "reviewed" and item["completion_note_id"]:
        note = next(d["notes"][0] for d in item["discussions"]
                    if d["notes"] and d["notes"][0]["id"] == item["completion_note_id"])
        return "passed", timestamp(note.get("created_at"))
    if not enabled or (reason == "baseline" and not item["review_needed"]):
        return "disabled", None
    if reason in ("threads_changed", "completion_pending", "unfinished"):
        return "recheck", None
    last = item["checkpoint"]
    state = "recheck" if last and last["kind"] == "reviewed" else "pending"
    return state, timestamp(item["diff"].get("created_at"))


def timestamp(date):
    return int(datetime.fromisoformat(date).timestamp()) if date else None


def summarize(monitor, item, entry, approved):
    mine = item["author"]["id"] == monitor.api.user_id
    monitor.observe(item)
    # Queue policy affects scheduling only. A manual review still counts.
    monitor.describe(item, review_existing=entry.review_existing)
    agent, human = open_threads(item, monitor.api.user_id)
    enabled = entry.monitor and (entry.include_own or not mine)
    state, since = agent_state(item, agent, enabled)
    last = item["checkpoint"]
    reviewed = last["version"] if last and last["kind"] == "reviewed" else None
    return dict(
        iid=item["iid"], reference=monitor.api.reference(item["iid"]),
        title=item["title"], web_url=item["web_url"], author=item["author"], mine=mine,
        draft=item["draft"], version=item["version"], reviewed_version=reviewed,
        agent=dict(state=state, open=agent, since=since, reason=item["reason"]),
        human=dict(approved=approved, open=human),
        rounds=monitor.state.reviewed_revisions(item["iid"]),
    )


def readiness(row):
    """Rank the decisions available to the author before unfinished agent work."""
    if row["draft"]:
        return 8
    state = row["agent"]["state"]
    if state == "passed":
        human = row["human"]
        if human["open"]:
            return 2
        return 0 if human["approved"] else 1
    return {"findings": 3, "reviewing": 4, "recheck": 5, "pending": 6}.get(state, 7)


def request_order(row):
    since = row["agent"]["since"]
    return readiness(row), since is None, since, -row["iid"]


def project_order(group):
    # The first root controls the project rank. Keep registry order for ties.
    rows = group["merge_requests"]
    return readiness(rows[0]) if rows else 9


def stack(rows):
    """Nest unique branch matches within the visible set, including forks."""
    sources = defaultdict(list)
    for row in rows:
        if version := row.get("version"):
            sources[version["source_repository"], version["source_branch"]].append(row["iid"])
    children = defaultdict(list)
    for row in rows:
        parent = None
        if version := row.get("version"):
            matches = sources[version["target_repository"], version["target_branch"]]
            if len(matches) == 1 and matches[0] != row["iid"]:
                parent = matches[0]
        row["parent"] = parent
        children[parent].append(row)

    ordered = []
    seen = set()

    def visit(row):
        if row["iid"] in seen:
            return
        seen.add(row["iid"])
        ordered.append(row)
        for child in children[row["iid"]]:
            visit(child)

    for row in children[None]:
        visit(row)
    for row in rows:
        if row["iid"] not in seen:  # Break a cycle without losing requests.
            row["parent"] = None
            visit(row)
    return ordered


def inventory(name, entry, mine):
    root = entry.checkout()
    project = mr_forge.projects.select(root)
    if project.name != name:
        raise ValueError(f"{root} is bound to {project.name!r}, expected {name!r}")
    if "review" not in project.capabilities:
        return None
    api = mr_forge.client(root, project)
    requests = [r for r in api.status_requests()
                if (entry.maintainer and not mine) or r["author"]["id"] == api.user_id]
    return project, api, requests


def read_request(api, iid):
    item = api.discussion_snapshot(iid)
    if item["state"] != "open":
        return None
    try:
        return item, api.approved(item), None
    except ERRORS as error:
        return item, None, f"approvals: {error}"


def collect(entries, args):
    """Bound remote concurrency and preserve registry order, including empty projects."""
    groups = []
    jobs = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        lists = {name: pool.submit(inventory, name, entry, args.mine)
                 for name, entry in entries.items()}
        for name, future in lists.items():
            entry = entries[name]
            group = dict(name=name, maintainer=entry.maintainer, monitor=entry.monitor,
                         merge_requests=[], errors=[])
            try:
                result = future.result()
                if result is None:
                    if args.project:
                        raise CheckError(f"{name} does not support review")
                    continue
                project, api, requests = result
                group["forge"] = project.forge
                tasks = [(request, pool.submit(read_request, api, request["iid"]))
                         for request in requests]
                jobs.append((group, entry, project, api, tasks))
            except ERRORS as error:
                group["errors"].append(str(error))
            groups.append(group)
    return groups, jobs


def fill(group, entry, monitor, tasks):
    api = monitor.api
    rows = []
    for request, task in tasks:
        ref = api.reference(request["iid"])
        try:
            if not (result := task.result()):
                continue
            item, approval, warning = result
            if warning:
                group["errors"].append(f"{ref} {warning}")
            row = summarize(monitor, item, entry, approval)
        except ERRORS as error:
            group["errors"].append(f"{ref} {error}")
            row = dict(request, reference=ref, mine=request["author"]["id"] == api.user_id,
                       version=None, reviewed_version=None, rounds=None,
                       agent=dict(state="unknown", open=None, since=None, reason="error"),
                       human=dict(approved=None, open=None))
        rows.append(row)
    # Ordering before nesting ranks roots and siblings without splitting stacks.
    group["merge_requests"] = stack(sorted(rows, key=request_order))


def status(args):
    try:
        entries = project_registry.load().projects
        if args.project:
            if args.project not in entries:
                raise CheckError(f"unknown project: {args.project}")
            entries = {args.project: entries[args.project]}
        groups, jobs = collect(entries, args)
        with mr_journal.preview() as db:
            for group, entry, project, api, tasks in jobs:
                monitor = Review(api, db, mr_forge.review_messages(project))
                fill(group, entry, monitor, tasks)
    except sqlite3.Error as error:
        raise CheckBlocked(f"cannot read MR state: {error}") from error
    incomplete = any(group["errors"] for group in groups)
    groups.sort(key=project_order)
    return dict(status="INCOMPLETE" if incomplete else "PASS", projects=groups)
