"""One scheduling turn per invocation. Desktop owns chat creation and archival."""

import json
from pathlib import Path

from ori.common.cli import command

from . import author, jobs, plan, tick


def run(args):
    with jobs.ledger() as db:
        if args.action == "plan":
            return jobs.schedule(db, plan.observe(), False)
        if args.action == "status":
            recent = db.execute("SELECT * FROM jobs WHERE ended IS NOT NULL "
                                "ORDER BY ended DESC, id DESC LIMIT 20")
            return dict(status="PASS", limits=jobs.limits(),
                        active=[jobs.describe(row) for row in jobs.active(db)],
                        recent=[jobs.describe(row) for row in recent])
        if args.action == "tick":
            return tick.run(db)
        if args.action == "start":
            return jobs.start(db, args.id)
        if args.action == "result":
            return author.result(db, args)
        if args.action == "bind":
            jobs.owner(db, args.id, args.thread)
        else:
            jobs.report(db, args.id, args.outcome)
        return dict(status="PASS", id=args.id)


def display(result):
    print(json.dumps(result, indent=2, ensure_ascii=False))


def add_commands(group):
    actions = group.add_subparsers(dest="action", required=True)
    group.set_defaults(display=display)
    command(actions, "plan", "refresh and preview available work", run)
    command(actions, "status", "list current and recent jobs without contacting the forge", run)
    command(actions, "tick", "reconcile workers and reserve the next launches", run)
    bind = command(actions, "bind", "associate a dispatched job with a new chat", run)
    start = command(actions, "start", "claim the assignment in this worker chat", run)
    result = command(actions, "result", "record one unpublished author outcome", run)
    result.add_argument("iid", type=int)
    result.add_argument("result", choices=("no_changes", "prepared", "failed", "superseded"))
    result.add_argument("--reason", required=True)
    result.add_argument("--head", help="full commit ID to save under the assigned prepared ref")
    result.add_argument("--repository", type=Path, default=Path.cwd())
    finish = command(actions, "finish", "report an interrupted assignment", run)
    for parser in (bind, start, finish):
        parser.add_argument("id", type=int)
    bind.add_argument("thread")
    finish.add_argument("outcome", choices=jobs.OUTCOMES)
