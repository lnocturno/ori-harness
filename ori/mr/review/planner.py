"""Map an MR revision to independently resumable investigation assignments."""

import time
import uuid

from ori.agents import cli_executor, profiles
from ori.investigation import runner
from ori.mr.review import passes as inventory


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


def create(review, iid, item, plan, threads, scope, extras):
    last = review.state.checkpoint(iid)
    thread_ids = review.threads.new_assignments(item, plan)
    initial = plan.get("initial_version")
    reference = initial or (last and (last.get("series_base") or last["version"]))
    changes = []
    if plan["action"] == "full_review" and scope != "empty":
        v = plan["version"]
        changes = inventory.changed_files(
            review.api.repo, v["base"], v["head"]
        )
    roles = inventory.assignments(
        plan["action"],
        scope,
        item["version"],
        reference,
        review.api.repo, thread_ids=thread_ids, changes=changes,
    )
    profile = profile_for(review, plan)
    slots = reviewers(roles, profile, extras)
    passes = dict(scope=scope, required=list(slots), assignments=slots, results={},
                  planned_at=int(time.time()))
    if plan["action"] == "full_review":
        passes["paths"] = [new for _, new in changes]
    else:
        if initial:
            passes["initial_roles"] = plan["initial_roles"]
        passes["series_base"] = None if initial else last["series_base"]
        paths = inventory.incremental_inventory(
            review.api.repo, last, plan["version"], initial=initial
        )
        if scope == "empty" and paths["carried_paths"]:
            raise ValueError("use standard scope to review outstanding paths")
        passes.update(paths)
    if plan.pop("partial", False):
        passes.update(partial=True, note_due=bool(slots))
    if "carried_candidates" in plan:
        passes["carried_candidates"] = plan.pop("carried_candidates")
    passes["closed_thread_ids"] = sorted(tid for tid, status in threads.items()
                                         if status in {"resolved", "missing"})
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
    batch = 2 if role == "series" else 1
    if role == "threads":
        paths = passes["thread_ids"]
        batch = passes.get("thread_batch", 1)
    task = issue(db, plan, slot, batch, role, paths, selected)
    passes.setdefault("issued_at", {}).setdefault(slot, int(time.time()))
    return task


def issue(db, plan, slot, batch, role, scope, selected, **context):
    passes = plan["passes"]
    version = plan["version"]
    project, = db.execute("SELECT project FROM owner").fetchone()
    run = runner.Run(project, f"review-{passes['sample']}", "review",
                     plan.get("brief", {}).get("instructions", ""), passes["planned_at"])
    assignment = runner.Assignment(
        run, slot, batch, role, version["head"],
        dict(version=version, previous=plan["reviewed_from"],
             intent=plan.get("brief", {}).get("intent", ""), **context),
        scope,
        selected["executor"], selected["model"], selected["effort"], selected.get("timeout"),
    )
    attempt = uuid.uuid4().hex
    assignment.start(db, attempt, time.time())
    return dict(id=assignment.id, slot=slot, role=role, attempt=attempt,
                executor=assignment.executor)


def issued(plan, attempt):
    for task in plan.get("issued", {}).values():
        if task["attempt"] == attempt:
            return task
    raise ValueError("stale or unknown review attempt")
