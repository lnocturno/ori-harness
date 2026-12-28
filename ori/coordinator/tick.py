"""One scheduling turn. Desktop alone creates, binds and archives chats."""

import tomllib
from pathlib import Path

from ori.agents.codex import state, threads
from ori.project import registry

from . import jobs, plan

COMMON = """Handle only assignment {id}. In the scheduling directory run
`ori coordinator start {id} --json` once. Stop on error or superseded.
Work in the returned repository. Keep tokens private. Do not run the scheduler,
take other work, approve, merge or close requests.

{role}

Successful operations record their own results. Only for an interruption,
run `ori coordinator finish {id} OUTCOME --json` in the scheduling directory.
Use superseded for changed inputs, failed for interruptions or blocked for
a hard stop. Do not retry policy stops. Report requests, revisions, links,
checks and unfinished work in Russian.

User instructions for this assignment
{instructions}"""

ROLE = {
    "review": "Only for claimed=true, follow $ori-mr-review on the returned claim, including "
              "all independent reviewers. Never start a second claim or edit code.",
    "autofix": "Follow Executor in $ori-mr-autofix on the assigned requests, parent first. "
               "Do not delegate. Use $ori-mr-publish and account for each eligible member.",
}


def settings():
    path = registry.settings()[0].with_name("coordinator.toml")
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    keys = {"scheduler_thread", "project_id", *ROLE}
    if set(data) != keys or not all(isinstance(v, str) and v.strip() for v in data.values()):
        raise ValueError(f"{path}: expected nonempty {', '.join(sorted(keys))}")
    if data["scheduler_thread"] != threads.current_thread():
        raise ValueError("run tick from the configured scheduler chat")
    return data


def launch(item, config):
    kind = item["kind"]
    prompt = COMMON.format(id=item["id"], role=ROLE[kind], instructions=config[kind])
    target = dict(type="project", projectId=config["project_id"], environment=dict(type="local"))
    return dict(prompt=prompt, title=item["title"], thinking="xhigh", target=target)


def run(db):
    config = settings()
    with state.reader() as local:
        chat = local.execute("SELECT cwd FROM threads WHERE id=? AND archived=0",
                             (config["scheduler_thread"],)).fetchone()
        if not chat or chat[0] != str(Path.cwd()):
            raise ValueError("expected the scheduler project directory")
        result = jobs.reconcile(db, local)
    limits = jobs.limits()
    capacity = min(limits["total"], limits["review"] + limits["autofix"])
    active = len(jobs.active(db))
    if active >= capacity:
        return dict(result, running=active, limits=limits, launch=[], blocked=[])
    scheduled = jobs.schedule(db, plan.observe(), True)
    for item in scheduled["launch"]:
        item["create_thread"] = launch(item, config)
    errors = result["errors"] + scheduled["errors"]
    return {**result, **scheduled, "errors": errors, "status": "INCOMPLETE" if errors else "PASS"}
