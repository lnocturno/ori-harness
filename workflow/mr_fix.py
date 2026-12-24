"""Inspect a request as its author without taking a review assignment."""

from pathlib import Path

import mr_forge
import mr_journal
import mr_threads
from git_ops import CheckError
from mr_contract import digest
from mr_messages import signed_finding
from mr_monitor import print_payload
from task_tree import require


def add_commands(actions, command):
    view = command(actions, "threads", "Inspect open agent findings on your request", run)
    view.add_argument("iid", type=int)
    view.add_argument("--repository", type=Path, default=Path.cwd())
    view.set_defaults(display=print_payload)


def snapshot(scope, item, thread, notes):
    """Stable across previews, specific to the account, request, diff and discussion."""
    return digest([scope, item["iid"], item["version"], item["target_tip"], item["draft"],
                   thread["id"], thread.get("outdated"), notes])


class Author(mr_journal.ReviewJournal):
    def __init__(self, api, db):
        super().__init__(db, api.scope)
        self.api = api

    def inspect(self, iid):
        item = self.api.snapshot(iid, ci=False)
        user = self.api.user_id
        require(item["iid"] == iid and item["state"] == "open" and item["version"],
                "expected an open request with a current revision")
        require(user and item["author"]["id"] == user, "expected your own request")
        owned = mr_threads.registered(self.db, self.scope, iid)
        missing = set(owned)
        threads, blocked = [], {}
        for discussion in item["discussions"]:
            tid = discussion["id"]
            if not mr_threads.owns(owned, discussion, user):
                root = next(iter(discussion["notes"]), None)
                if (discussion["status"] == "open" and root and root["author"]["id"] == user
                        and signed_finding(root["body"])):
                    blocked[tid] = "unverified root"
                continue
            missing.remove(tid)
            if discussion["status"] != "open":
                continue
            notes = [n for n in discussion["notes"] if not n.get("system")]
            if any(n["author"]["id"] != user for n in notes):
                blocked[tid] = "other participants"
                continue
            thread = dict(discussion, notes=notes)
            threads.append(dict(thread, snapshot=snapshot(self.scope, item, thread, notes)))
        for tid in missing:
            blocked[tid] = "missing or changed root"
        return dict(iid=iid, web_url=item["web_url"], version=item["version"], draft=item["draft"],
                    target_tip=item["target_tip"], threads=threads, blocked=blocked)


def run(args):
    try:
        require(args.iid > 0, "expected a positive request number")
        project, api = mr_forge.open_forge(args.repository, "review")
        with mr_journal.preview() as db:
            result = Author(api, db).inspect(args.iid)
        return dict(status="PASS", project=project.name, language=project.review_language, **result)
    except (ValueError, KeyError, TypeError) as exc:
        raise CheckError(str(exc)) from exc
