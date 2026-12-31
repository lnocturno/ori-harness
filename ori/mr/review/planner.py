"""Map an MR revision to independently resumable investigation assignments."""

import time
import uuid

from ori.agents import cli_executor, profiles
from ori.investigation import runner
from ori.mr.review import passes as inventory
from ori.mr.review.plan import exhausted_threads, role_of, thread_scope


def reviewers(roles, profile, extras):
    slots = {role: dict(profile, role=role) for role in roles}
    for spec in extras:
        role, _, model = spec.partition("=")
        if role not in roles or not model.strip() or "=" in model:
            raise ValueError("specify an assigned role and model as ROLE=MODEL")
        number = 1 + sum(row["role"] == role for row in slots.values())
        if model == "kimi":
            model, effort = cli_executor("kimi").settings(None, None, resolve=True)
            selected = dict(executor="kimi", model=model, effort=effort, timeout=2400)
        else:
            selected = dict(profile, model=model)
        slots[f"{role}{number}"] = dict(selected, role=role)
    return slots


def profile_for(review, plan):
    if "profile" not in plan:
        plan["profile"] = review.profile or profiles.load()["review"]
    return plan["profile"]


def assign_threads(review, plan):
    """Late replies can introduce the first discussion after file planning."""
    passes = plan["passes"]
    if "threads" in passes["required"] and "threads" not in passes.get("assignments", {}):
        passes.setdefault("assignments", {}).update(
            reviewers(["threads"], profile_for(review, plan), ())
        )


def create(review, iid, item, plan, scope, extras):
    eligible = set(review.threads.candidates(item))
    exhausted = exhausted_threads(plan.get("budget", {}))
    thread_ids = sorted(eligible - exhausted) + sorted(eligible & exhausted)
    previous = None
    if plan["action"] == "incremental_review":
        last = review.state.checkpoint(iid)
        previous = last["version"]
        if scope == "empty" and any(
            role_of(slot) != "threads" for slot in inventory.incomplete_roles(last["passes"])
        ):
            raise ValueError("review outstanding paths before selecting empty scope")
    changes = [] if scope == "empty" else inventory.revision_changes(
        review.api.repo, item["version"], previous
    )
    roles = inventory.assignments(
        plan["action"],
        scope,
        item["version"],
        previous,
        review.api.repo, thread_ids=thread_ids, changes=changes,
    )
    profile = profile_for(review, plan)
    slots = reviewers(roles, profile, extras)
    passes = dict(scope=scope, required=list(slots), assignments=slots, results={},
                  planned_at=int(time.time()))
    if previous:
        passes["previous_version"] = previous
    passes["paths"] = list(dict.fromkeys(new for _, new in changes))
    passes["renames"] = [(old, new) for old, new in changes if old != new]
    if plan.pop("partial", False):
        passes.update(partial=True, note_due=bool(slots))
    if "carried_candidates" in plan:
        passes["carried_candidates"] = plan.pop("carried_candidates")
    if "threads" in slots:
        passes["thread_ids"] = thread_ids
        review.threads.pin_assignments(item, passes)
    return passes


def start(db, plan, slot):
    """Pin the request, scope and executor before making a private grant visible."""
    passes = plan["passes"]
    selected = passes["assignments"][slot]
    role = selected["role"]
    paths = passes.get("assigned_paths", {}).get(slot, passes["paths"])
    batch = passes.get("file_batch", 1)
    if role == "threads":
        paths = thread_scope(passes, slot)
        # A partial replica may resume on a smaller scope than its peers.
        batch = passes.get("thread_batch", 1)
        scopes = passes.setdefault("thread_scopes", {})
        if slot in scopes and scopes[slot] != paths:
            batch = passes["thread_batch"] = batch + 1
        scopes[slot] = paths
    task = issue(db, plan, slot, batch, role, paths, selected)
    if role == "threads":
        task["threads"] = {tid: passes["thread_seen"][tid] for tid in paths}
    return task


def role_brief(plan, role):
    brief = plan.get("brief", {})
    if role == "threads":
        return brief | plan["passes"].get("thread_brief", {})
    return brief


def issue(db, plan, slot, batch, role, scope, selected, **context):
    passes = plan["passes"]
    version = plan["version"]
    project, = db.execute("SELECT project FROM owner").fetchone()
    run = runner.Run(project, f"review-{passes['sample']}", "review",
                     plan.get("brief", {}).get("instructions", ""), passes["planned_at"])
    assignment = runner.Assignment(
        run, slot, batch, role, version["head"],
        dict(version=version, previous=plan["reviewed_from"],
             intent=role_brief(plan, role).get("intent", ""), **context),
        scope,
        selected["executor"], selected["model"], selected["effort"], selected.get("timeout"),
    )
    attempt = uuid.uuid4().hex
    started = time.time()
    assignment.start(db, attempt, started)
    if slot in passes["required"]:
        passes.setdefault("issued_at", {})[slot] = int(started)
    return dict(id=assignment.id, slot=slot, role=role, attempt=attempt,
                executor=assignment.executor)


def issued(plan, attempt):
    for task in plan.get("issued", {}).values():
        if task["attempt"] == attempt:
            return task
    raise ValueError("stale or unknown review attempt")
