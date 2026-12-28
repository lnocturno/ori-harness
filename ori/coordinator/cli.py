"""One scheduling turn per invocation. Desktop owns chat creation and archival."""

import json

from ori.agents.codex import state as codex
from ori.common.cli import command

from . import jobs, plan


def run(args):
    with jobs.ledger() as db:
        if args.action == "plan":
            return jobs.schedule(db, plan.observe(), args.dispatch)
        if args.action == "status":
            recent = db.execute("SELECT * FROM jobs WHERE ended IS NOT NULL "
                                "ORDER BY ended DESC, id DESC LIMIT 20")
            return dict(status="PASS", limits=jobs.limits(),
                        active=[jobs.describe(row) for row in jobs.active(db)],
                        recent=[jobs.describe(row) for row in recent])
        if args.action == "reconcile":
            with codex.reader() as state:
                return jobs.reconcile(db, state)
        if args.action == "start":
            return jobs.start(db, args.id)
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
    preview = command(actions, "plan", "refresh and preview available work", run)
    preview.add_argument("--dispatch", action="store_true", help="reserve the selected jobs")
    command(actions, "status", "list current and recent jobs without contacting the forge", run)
    command(actions, "reconcile", "collect terminal workers and return chats to archive", run)
    bind = command(actions, "bind", "associate a dispatched job with a new chat", run)
    start = command(actions, "start", "claim the assignment in this worker chat", run)
    finish = command(actions, "finish", "report this worker's outcome before stopping", run)
    for parser in (bind, start, finish):
        parser.add_argument("id", type=int)
    bind.add_argument("thread")
    finish.add_argument("outcome", choices=jobs.OUTCOMES)
