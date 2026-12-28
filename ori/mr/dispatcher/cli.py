"""One scheduling turn per invocation. Desktop owns chat creation and archival."""

import json
from pathlib import Path

from ori.common.cli import command

from . import author, jobs, plan, queue, report, store, tick


def run(args):
    with store.ledger() as db:
        if args.action == "plan":
            return tick.schedule(db, plan.observe())
        if args.action == "status":
            recent = db.execute("SELECT * FROM attempts WHERE ended IS NOT NULL "
                                "ORDER BY ended DESC, id DESC LIMIT 20")
            return dict(status="PASS", limits=queue.limits(), pending=store.waiting(db),
                        active=[store.attempt(row) for row in store.active(db)],
                        recent=[store.attempt(row) for row in recent])
        if args.action == "tick":
            return tick.run(db)
        if args.action == "report":
            return report.close(db, args.round)
        if args.action == "start":
            return jobs.start(db, args.id)
        if args.action == "result":
            return author.result(db, args)
        if args.action == "bind":
            jobs.owner(db, args.id, args.thread)
        else:
            jobs.report(db, args.id, args.reason)
        return dict(status="PASS", id=args.id)


def display(result):
    print(result["text"] if "text" in result else json.dumps(result, indent=2, ensure_ascii=False))


def add_commands(group):
    actions = group.add_subparsers(dest="action", required=True)
    group.set_defaults(display=display)
    command(actions, "plan", "refresh and preview available work", run)
    command(actions, "status", "list current and recent jobs without contacting the forge", run)
    command(actions, "tick", "reconcile workers and reserve the next launches", run)
    summary = command(actions, "report", "close or read a scheduling round", run)
    summary.add_argument("round", type=int)
    bind = command(actions, "bind", "associate a dispatched job with a new chat", run)
    start = command(actions, "start", "claim the assignment in this worker chat", run)
    result = command(actions, "result", "record one unpublished author outcome", run)
    result.add_argument("iid", type=int)
    result.add_argument("result", choices=("no_changes", "prepared", "interrupted"))
    result.add_argument("--reason", required=True)
    result.add_argument("--head", help="full commit ID to save under the assigned prepared ref")
    result.add_argument("--repository", type=Path, default=Path.cwd())
    finish = command(actions, "finish", "report an interrupted assignment", run)
    for parser in (bind, start, finish):
        parser.add_argument("id", type=int)
    bind.add_argument("thread")
    finish.add_argument("--reason", required=True)
