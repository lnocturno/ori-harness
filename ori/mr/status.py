"""Read personal merge requests and maintainer queues across registered projects."""

import sqlite3
from collections import defaultdict
from datetime import datetime

import ori.mr.inventory as inventory
import ori.mr.state as mr_journal
from ori.common.git import CheckBlocked
from ori.mr import chats
from ori.mr.observations import assess


def open_threads(item, user_id):
    agent = human = 0
    for thread in item["discussions"]:
        if thread["status"] != "open":
            continue
        root = thread["notes"][0]
        if (root["author"]["id"] == user_id
                and (thread.get("agent_created") or thread["signed"])):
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


def summarize(state, item, entry, user_id, reference, approved):
    mine = item["author"]["id"] == user_id
    assess(state, item, user_id, review_existing=entry.review_existing)
    agent, human = open_threads(item, user_id)
    enabled = entry.monitor and (entry.include_own or not mine)
    phase, since = agent_state(item, agent, enabled)
    last = item["checkpoint"]
    reviewed = last["version"] if last and last["kind"] == "reviewed" else None
    return dict(
        iid=item["iid"], reference=reference,
        title=item["title"], web_url=item["web_url"], author=item["author"], mine=mine,
        draft=item["draft"], version=item["version"], reviewed_version=reviewed,
        agent=dict(state=phase, open=agent, since=since, reason=item["reason"]),
        human=dict(approved=approved, open=human),
        rounds=state.reviewed_revisions(item["iid"]),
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


def stack(rows, *, strict=False):
    """Keep ambiguous rows visible in status, but never assign them for editing."""
    sources = defaultdict(list)
    for row in rows:
        if version := row.get("version"):
            sources[version["source_repository"], version["source_branch"]].append(row["iid"])
    if strict and any(len(ids) > 1 for ids in sources.values()):
        raise ValueError("multiple open requests for one source branch")
    children = defaultdict(list)
    for row in rows:
        parent = None
        if version := row.get("version"):
            matches = sources[version["target_repository"], version["target_branch"]]
            if len(matches) == 1 and (strict or matches[0] != row["iid"]):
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
            if strict:
                raise ValueError("cyclic request dependencies")
            row["parent"] = None
            visit(row)
    return ordered


def fill(group, state, data, entry, args, links):
    rows = []
    user = data["user_id"]
    for item in data["requests"]:
        own = item["author"]["id"] == user
        if not own and (args.mine or not entry.maintainer):
            continue
        ref = item["reference"]
        if item.get("warning"):
            group["errors"].append(f"{ref} {item['warning']}")
        if "error" in item:
            group["errors"].append(f"{ref} {item['error']}")
            row = dict(item, mine=own, version=None, reviewed_version=None, rounds=None,
                       agent=dict(state="unknown", open=None, since=None, reason="error"),
                       human=dict(approved=None, open=None))
        else:
            row = summarize(state, item, entry, user, ref, item["approved"])
        version, target = row["version"], item.get("target_tip")
        row.update(target_tip=target,
                   needs_rebase=version["base"] != target if version and target else None,
                   ci=item.get("ci"), synthetic_ci=item.get("synthetic_ci"))
        chat = links.get((data["scope"], row["iid"]))
        if args.json:
            row["chat_url"] = chat.url if chat else None
        else:
            row["chat"] = chat
        rows.append(row)
    group["merge_requests"] = stack(sorted(rows, key=request_order))


def status(args):
    entries = inventory.registered(args.project)
    # Never hold a SQLite transaction across a network request.
    results = list(inventory.collect(entries, refresh=args.refresh, required=bool(args.project)))
    links = chats.links()
    groups = []
    try:
        with mr_journal.reader() as db:
            for name, result, error in results:
                entry = entries[name]
                group = dict(name=name, maintainer=entry.maintainer, monitor=entry.monitor,
                             merge_requests=[], errors=[error] if error else [])
                groups.append(group)
                if result:
                    _, project, data = result
                    group.update(forge=project.forge, account=data["user_id"],
                                 **inventory.age(data))
                    state = mr_journal.ReviewJournal(db, data["scope"])
                    fill(group, state, data, entry, args, links)
    except sqlite3.Error as error:
        raise CheckBlocked(f"cannot read MR state: {error}") from error
    incomplete = any(group["errors"] for group in groups)
    return dict(status="INCOMPLETE" if incomplete else "PASS", projects=groups)
