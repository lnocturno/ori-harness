"""Model and liveness evidence belongs to a particular issued reviewer."""

from ori.agents.codex import runs
from ori.mr.model import model_ids


def observe(plan, role, models=None):
    """Collect metadata without treating an interrupted turn as a pass."""
    task = plan.get("issued", {}).get(role)
    if not task:
        return
    name = task.get("dispatch", {}).get("task_name")
    turn = None
    if name and not models:
        turn = runs.reviewer_turn(plan.get("coordinator"), "/root/" + name)
        if turn and turn[1]:
            try:
                models = model_ids([turn[1]])
            except ValueError:
                # A non-public runtime label must not block a journal write.
                models = []
    attempts = plan["passes"].setdefault("attempts", {})
    attempt = attempts.setdefault(task["attempt"], dict(role=role, models=[], entries=[]))
    passes = plan["passes"]
    report = passes["results"].get(role) or passes.get("in_progress", {}).get(role)
    attempt["entries"] = [
        report["ids"][index]
        for index in plan.get("receipts", {}).get(role, {}).values()
    ]
    if models:
        attempt["models"] = model_ids(models)
    return turn and turn[0]


def entry_models(identity, attempts, report):
    """Use a direct pass only when no journal attempt owns this observation."""
    sources = [a for a in attempts if identity in a["entries"]]
    if not sources:
        return report.get("models", [])
    return model_ids([model for a in sources for model in a["models"]])


def finding_models(passes, key):
    if carried := passes.get("carried_candidates", {}).get(key):
        return carried["models"]
    report = next((r for r in passes["results"].values() if key in r["ids"]), {})
    return entry_models(key, passes.get("attempts", {}).values(), report)


def progress(plan, pending):
    """Distinguish a live turn, an issued task and a retry between claims."""
    phases = {}
    for role in pending:
        if role in plan.get("issued", {}) and role not in plan.get("stopped", ()):
            phases[role] = "running" if observe(plan, role) == "running" else "awaiting"
        elif role in plan["passes"].get("interruptions", {}):
            phases[role] = "retry"
        else:
            phases[role] = "waiting"
    return phases
