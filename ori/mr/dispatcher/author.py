"""Bind a scheduled author to one immutable stack and its confirmed updates."""

import json
import sqlite3

from ori.agents.codex import threads
from ori.common.git import CheckBlocked, CheckError, git, git_predicate
from ori.common.task_tree import require
from ori.mr import state
from ori.mr.autofix import require_enabled
from ori.mr.forge import bind
from ori.mr.observations import assess_requests, compact
from ori.mr.review.revision import identify
from ori.mr.threads import conversation
from ori.project import selection
from ori.snapshot.worktree import resolve_commit

from . import plan
from .store import ledger, path, task


def start(db, ident, job, project, api, selected):
    """Revalidate only the reserved tree, including dependency-only members."""
    from ori.mr.fix import Author

    require(api.scope == job.scope, "author project or account changed")
    items = {}
    for iid in job.members:
        item = api.author_snapshot(iid)
        if (not item or item["iid"] != iid or item["state"] != "open" or item["draft"]
                or not item["version"] or item["author"]["id"] != api.user_id):
            return None
        items[iid] = item
    with state.reader(project.name) as source:
        worker = Author(api, source)
        for iid, item in items.items():
            identify(item, api.repo, worker.state.progress(iid))
        data = dict(scope=api.scope, user_id=api.user_id,
                    requests=[compact(item) for item in items.values()])
        assess_requests(worker.state, data)
        for candidate, group in plan.autofixes(job.project, project, data, db, selected):
            if candidate.key == job.key and candidate.members == tuple(job.members):
                pin_stack(worker, group, items)
                break
        else:
            return None
    # Release the project snapshot before acquiring the global queue writer.
    capture(db, ident, group)
    for member in group:
        del member["feedback"]
    return group


def pin_stack(worker, group, items):
    """Pin every original range from the same reads that validated the assignment."""
    for member in group:
        if not member["actionable"]:
            continue
        iid = member["iid"]
        snapshot = worker.inspect_snapshot(iid, items[iid])
        ref = snapshot["prepared_ref"]
        saved = git(worker.api.repo, "rev-parse", "--verify", "--quiet", ref, check=False)
        require(saved.returncode in (0, 1), "could not inspect prepared ref")
        member.update(fix_snapshot=snapshot["fix_snapshot"], prepared_ref=ref,
                      prepared_sha=saved.stdout.strip())


def capture(db, ident, group):
    with db:
        db.executemany("INSERT INTO author_work(job,iid,pin) VALUES (?,?,?)",
                       [(ident, row["iid"], json.dumps(row)) for row in group])


def worker_attempt(db):
    return db.execute("SELECT * FROM attempts WHERE thread=?",
                      (threads.current_thread(),)).fetchone()


def scheduled():
    """Detect a dispatcher worker before opening a forge for an otherwise local command."""
    if not threads.current_thread() or not path().exists():
        return False
    with ledger() as db:
        return worker_attempt(db) is not None


def current(db, project, scope, iid):
    row = worker_attempt(db)
    if not row:
        return None
    job = task(row)
    require(job.kind == "autofix" and job.project == project and job.scope == scope
            and row["started"] and not row["ended"] and not row["reason"],
            "expected this project's active author assignment")
    work = db.execute("SELECT * FROM author_work WHERE job=? AND iid=?",
                      (row["id"], iid)).fetchone()
    require(work and not work["result"], "expected a pending member of the assigned stack")
    pin = json.loads(work["pin"])
    require(pin.get("fix_snapshot"), "request is dependency information only")
    return row["id"], pin


def target(db, ident, pin):
    if pin["parent"] is not None:
        parent = db.execute("SELECT * FROM author_work WHERE job=? AND iid=?",
                            (ident, pin["parent"])).fetchone()
        if parent["result"] == "published":
            return parent["sha"]
        require(not json.loads(parent["pin"]).get("fix_snapshot")
                or parent["result"] == "no_changes", "parent publication is pending")
    return pin["target_tip"]


def assignment(project, scope, iid):
    if not threads.current_thread() or not path().exists():
        return None
    with ledger() as db:
        return current(db, project, scope, iid)


def advance(work, project, scope, snapshot):
    """Credit only a verified reply against the previously pinned discussions."""
    ident, pin = work
    require(snapshot["before_reply"] == pin["fix_snapshot"],
            "other discussions changed during author reply")
    with ledger() as db, db:
        db.execute("BEGIN IMMEDIATE")
        require(current(db, project, scope, pin["iid"]) == work, "author assignment changed")
        pin["fix_snapshot"] = snapshot["fix_snapshot"]
        for discussion in snapshot["threads"]:
            tid = str(discussion["id"])
            messages = conversation(discussion["notes"])
            if messages != pin["feedback"][tid][0]:
                pin["feedback"][tid] = [messages, None]
        db.execute("UPDATE author_work SET pin=? WHERE job=? AND iid=?",
                   (json.dumps(pin), ident, pin["iid"]))


def guard(api, plan, supplied=None):
    """A missing CLI flag must never downgrade a worker to ordinary publication."""
    work = assignment(plan["local_project"], api.scope, plan["existing"])
    if not work:
        return None
    with ledger() as db:
        ident, pin = work
        version = pin["version"]
        require((plan["source"], plan["source_tip"], plan["target"]) ==
                (version["source_branch"], version["head"], version["target_branch"])
                and plan["base"] == plan["target_tip"] == target(db, ident, pin),
                "publication differs from the original author assignment")
        require(supplied in (None, pin["fix_snapshot"]), "author snapshot changed")
        return ident, pin


def record(db, ident, iid, result, sha=None, reason=None):
    saved = db.execute("""UPDATE author_work SET result=?, sha=?, reason=?,
                          pin=json_set(pin, '$.recorded_at', unixepoch())
                          WHERE job=? AND iid=? AND result IS NULL""",
                       (result, sha, reason, ident, iid))
    require(saved.rowcount, "author result already recorded")


def save_prepared(repo, ref, previous, head, target_tip):
    sha = resolve_commit(repo, head)
    require(git_predicate(repo, "merge-base", "--is-ancestor", target_tip, sha),
            "prepared result does not include its assigned target")
    git(repo, "update-ref", "--no-deref", ref, sha, previous)
    return sha


def remove_prepared(api, project, iid, ref, previous, published_head):
    require(git_predicate(api.repo, "merge-base", "--is-ancestor", previous, published_head),
            "prepared commit outside the published history")
    with state.request_lock(api.scope, iid):
        require_enabled(project, api.scope, iid)
        removed = git(api.repo, "update-ref", "--no-deref", "-d", ref, previous, check=False)
        require(not removed.returncode, "prepared ref changed or could not be removed")


def published(api, plan, work):
    ident, pin = work
    with ledger() as db, db:
        require(current(db, plan["local_project"], api.scope, pin["iid"]) == work,
                "author assignment changed")
        record(db, ident, pin["iid"], "published", plan["head"])
    # The push is confirmed even if selection was revoked during readback.
    if pin["prepared_sha"]:
        try:
            remove_prepared(api, plan["local_project"], pin["iid"], pin["prepared_ref"],
                            pin["prepared_sha"], plan["head"])
        except (CheckBlocked, CheckError, OSError, sqlite3.Error, ValueError) as exc:
            return f"retained prepared ref: {exc}"


def result(db, args):
    """Record a local outcome. Only the publisher can mark a member published."""
    from ori.mr.fix import Author

    project, api = bind.open_forge(selection.checkout(args), "review")
    work = current(db, project.name, api.scope, args.iid)
    if args.result in ("prepared", "no_changes"):
        item = api.discussion_snapshot(args.iid)
        with state.reader(project.name) as source:
            snapshot = Author(api, source).inspect_snapshot(args.iid, item)
    with state.request_lock(api.scope, args.iid), db:
        db.execute("BEGIN IMMEDIATE")
        require(current(db, project.name, api.scope, args.iid) == work, "author assignment changed")
        require(work, "expected a scheduled author")
        ident, pin = work
        require(bool(args.head) == (args.result == "prepared"), "only prepared needs --head")
        require(args.reason.strip(), "explain the member outcome")
        sha = None
        if args.result in ("prepared", "no_changes"):
            require_enabled(project.name, api.scope, args.iid)
            expected = (pin["target_tip"] if args.result == "prepared"
                        else target(db, ident, pin))
            require(not snapshot["draft"] and snapshot["fix_snapshot"] == pin["fix_snapshot"]
                    and snapshot["target_tip"] == expected, "author request changed")
            if args.head:
                sha = save_prepared(api.repo, pin["prepared_ref"], pin["prepared_sha"],
                                    args.head, expected)
        record(db, ident, args.iid, args.result, sha, args.reason)
    return dict(status="PASS", project=project.name, iid=args.iid, result=args.result, sha=sha)


def outcomes(db, ident):
    return [dict(row) for row in db.execute("""
        SELECT iid, result, sha, reason FROM author_work WHERE job=?
        AND json_extract(pin, '$.fix_snapshot') IS NOT NULL ORDER BY rowid
    """, (ident,))]


def interruption(members):
    if not members:
        return "missing author assignment"
    for member in members:
        if member["result"] not in ("published", "no_changes"):
            return member["reason"] or "missing author result"
