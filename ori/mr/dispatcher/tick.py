"""One scheduling turn. Desktop alone creates, binds and archives chats."""

import json
import time
import tomllib
from pathlib import Path

from ori.agents.codex import runs, state, threads
from ori.mr import inventory
from ori.project import registry

from . import jobs, plan, queue, store

# Leave time to bind the final batch and report before the next 15-minute poll.
REFILL_SECONDS = 12 * 60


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
    return dict(prompt=prompt, title=item["title"], thinking="xhigh", target=target)


def open_round(db, turn):
    row = db.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT 1").fetchone()
    if not row or row["id"] != turn or row["report"]:
        raise ValueError("expected the latest open dispatcher round")
    return row


def wait_for_completion(db, local, turn):
    """Wait outside all transactions. Only a stopped tree warrants another forge scan."""
    while True:
        remaining = open_round(db, turn)["created"] + REFILL_SECONDS - time.time()
        workers = [r["thread"] for r in store.active(db) if r["thread"]]
        if remaining <= 0 or not workers:
            return False
        if any(runs.terminal(local, thread) for thread in workers):
            return True
        time.sleep(min(15, remaining))


def accumulate(previous, batch):
    """Keep the report cumulative while sending Desktop only new requests."""
    launched = previous["launch"] + batch["launch"]
    ids = {item["id"] for item in launched}
    active = [item for item in batch["active"] if item["id"] not in ids]
    archived = {item["thread"] for item in previous["archive"]}
    batch["archive"] = [item for item in batch["archive"] if item["thread"] not in archived]
    errors = list(dict.fromkeys(previous["errors"] + batch["errors"]))
    return dict(batch, active=active, launch=launched, errors=errors,
                status="INCOMPLETE" if errors else "PASS",
                archive=previous["archive"] + batch["archive"],
                finished=previous["finished"] + batch["finished"])


def schedule(db, observed, local=None, *, refill=None):
    """Serialize reconciliation and reservations. Preview rolls back all queue writes."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if refill is None:
            turn = db.execute("INSERT INTO rounds DEFAULT VALUES").lastrowid
        else:
            turn = refill
            previous = json.loads(open_round(db, turn)["snapshot"])
        result = jobs.reconcile(db, local, turn) if local is not None else None
        work = queue.schedule(db, plan.evaluate(*observed, ledger=db), turn)
        if local is None:
            db.rollback()
            return dict(work, status="INCOMPLETE" if work["errors"] else "PASS")
        errors = result["errors"] + work["errors"]
        batch = dict(result, **work, round=turn)
        batch.update(errors=errors, status="INCOMPLETE" if errors else "PASS")
        snapshot = accumulate(previous, batch) if refill is not None else batch
        db.execute("UPDATE rounds SET snapshot=? WHERE id=?", (json.dumps(snapshot), turn))
        return batch


def run(db, *, refill=None):
    config = settings()
    with state.reader() as local:
        chat = local.execute("SELECT cwd FROM threads WHERE id=? AND archived=0",
                             (config["dispatcher_thread"],)).fetchone()
        if not chat or chat[0] != str(Path.cwd()):
            raise ValueError("expected the dispatcher project directory")
        if refill is not None and not wait_for_completion(db, local, refill):
            return dict(status="PASS", round=refill, refill=False, launch=[], archive=[], errors=[])
        try:
            observed = plan.observe()
        except inventory.ERRORS as exc:
            observed = [], [str(exc)]
        result = schedule(db, observed, local, refill=refill)
    # Store only the assignment. Never persist permissions in a round report.
    launchers = [dict(id=item["id"], create_thread=launch(item, config))
                 for item in result["launch"]]
    watch = bool(launchers or result["active"]) and not result["errors"]
    if refill is not None and not result["finished"]:
        watch = False
    return dict(status=result["status"], round=result["round"], launch=launchers, refill=watch,
                archive=result["archive"], errors=result["errors"])
