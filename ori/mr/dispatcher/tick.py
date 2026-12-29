"""One scheduling turn. Desktop alone creates, binds and archives chats."""

import json
import tomllib
from pathlib import Path

from ori.agents import profiles
from ori.agents.codex import state, threads
from ori.common.git import CheckError
from ori.mr import inventory
from ori.project import registry

from . import jobs, plan, queue

START = """Run `ori mr dispatcher start {id} --json` once in the scheduling directory.
Stop on error or claimed=false. Work in the returned repository.
Keep tokens private. Do not run `ori mr dispatcher tick` or take other work."""

PROMPTS = {
    "review": """{title} (assignment {id})
Coordinate an independent code review with $ori-mr-review.

{start}

Use the returned claim, pinned revision and project guidance.
Check publication_due and reconcile authorized journal work first.
Dispatch all assigned reviewers. Follow the skill's instructions for
completing or interrupting a scheduled review.""",
    "autofix": """Handle only assignment {id}.
{start}
Do not approve, merge or close requests.

Follow Executor in $ori-mr-autofix on the assigned requests, parent first.
Do not delegate. Use $ori-mr-publish and account for each eligible member.

Successful operations record their own results. If interrupted after a
successful start, run `ori mr dispatcher finish {id} --reason CODE --json` in
the scheduling directory. Choose CODE from {reasons}. Use cyber_policy for
a confirmed policy stop. Optional --detail must omit secrets and forge text.""",
}

REPORT = """Report requests, revisions, links, checks and unfinished work in Russian.

User instructions for this assignment
{instructions}"""


def settings():
    path = registry.settings()[0].with_name("dispatcher.toml")
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    keys = {"dispatcher_thread", "project_id", *PROMPTS}
    if set(data) != keys or not all(isinstance(v, str) and v.strip() for v in data.values()):
        raise ValueError(f"{path}: expected nonempty {', '.join(sorted(keys))}")
    if data["dispatcher_thread"] != threads.current_thread():
        raise ValueError("run tick from the configured dispatcher chat")
    return data


def launch(item, config):
    kind = item["kind"]
    prompt = PROMPTS[kind].format(id=item["id"], title=item["title"],
                                  start=START.format(id=item["id"]),
                                  reasons=", ".join(jobs.WORKER_REASONS))
    prompt += "\n\n" + REPORT.format(instructions=config[kind])
    target = dict(type="project", projectId=config["project_id"], environment=dict(type="local"))
    profile = item["profile"]
    return dict(prompt=prompt, title=item["title"], target=target,
                model=profile["model"], thinking=profile["effort"])


def schedule(db, observed, local=None):
    """Serialize reconciliation and reservations. Preview rolls back all queue writes."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        turn = db.execute("INSERT INTO rounds DEFAULT VALUES").lastrowid
        result = jobs.reconcile(db, local, turn) if local is not None else None
        try:
            settings = profiles.load()
            for kind in PROMPTS:
                if settings[kind]["effort"] not in queue.DESKTOP_EFFORTS:
                    raise CheckError(f"unsupported Desktop effort for [{kind}]")
        except (CheckError, OSError, ValueError) as exc:
            # Commit recovery even if no new worker can be launched this round.
            work = queue.schedule(db, ([], [], set(), [*observed[1], str(exc)]), turn, {})
        else:
            work = queue.schedule(db, plan.evaluate(*observed, ledger=db), turn, settings)
        if local is None:
            db.rollback()
            return dict(work, status="INCOMPLETE" if work["errors"] else "PASS")
        errors = result["errors"] + work["errors"]
        snapshot = dict(result, **work, round=turn)
        snapshot.update(errors=errors, status="INCOMPLETE" if errors else "PASS")
        db.execute("UPDATE rounds SET snapshot=? WHERE id=?", (json.dumps(snapshot), turn))
        return snapshot


def run(db):
    config = settings()
    with state.reader() as local:
        chat = local.execute("SELECT cwd FROM threads WHERE id=? AND archived=0",
                             (config["dispatcher_thread"],)).fetchone()
        if not chat or chat[0] != str(Path.cwd()):
            raise ValueError("expected the dispatcher project directory")
        try:
            observed = plan.observe()
        except inventory.ERRORS as exc:
            observed = [], [str(exc)]
        result = schedule(db, observed, local)
    # Store only the assignment. Never persist permissions in a round report.
    launchers = [dict(id=item["id"], create_thread=launch(item, config))
                 for item in result["launch"]]
    return dict(status=result["status"], round=result["round"], launch=launchers,
                archive=result["archive"], errors=result["errors"])
