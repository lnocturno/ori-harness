"""Handle approved author responses without taking a review assignment."""

import sys
import time
from contextlib import contextmanager

import ori.mr.forge.bind as mr_forge
import ori.mr.stacks as mr_stacks
import ori.mr.state as mr_journal
import ori.mr.threads as mr_threads
from ori.common.cli import command
from ori.common.git import CheckError
from ori.common.task_tree import require
from ori.journal import query, store
from ori.mr.autofix import require_enabled
from ori.mr.dispatcher import author
from ori.mr.model import LINEAGE, digest
from ori.mr.review.messages import signed_finding
from ori.project import selection
from ori.project import sources as project_sources
from ori.snapshot.worktree import resolve_commit


def add_commands(actions, print_payload):
    stacks = command(actions, "stacks", "Find rebases, failing checks and review findings",
                     mr_stacks.discover)
    stacks.add_argument("--project", help="only this registered project")
    stacks.set_defaults(display=print_payload)
    prepared = command(actions, "prepared", "Save or retire a manual autofix candidate",
                       update_prepared)
    prepared.add_argument("iid", type=int)
    prepared.add_argument("--fix-snapshot", required=True, help="original discussion pin")
    prepared.add_argument("--target-tip", required=True, help="original target SHA")
    prepared.add_argument("--previous", required=True, help="inspected SHA or empty for creation")
    action = prepared.add_mutually_exclusive_group(required=True)
    action.add_argument("--head", help="save this provisional commit")
    action.add_argument("--published", help="remove a candidate included in this confirmed head")
    selection.arguments(prepared)
    prepared.set_defaults(display=print_payload)
    for name, description in (
        ("threads", "Inspect open agent findings on your request"),
        ("decline", "Reply to a contested agent finding and leave it open"),
        ("defer", "Explain and resolve an agent finding recorded in the issue journal"),
    ):
        parser = command(actions, name, description, run)
        parser.add_argument("iid", type=int)
        parser.add_argument("--autofix", action="store_true",
                            help="require current project and request autofix selection")
        selection.arguments(parser)
        parser.set_defaults(display=print_payload)
        if name != "threads":
            parser.add_argument("thread", help="registered discussion ID, pipe the reply on stdin")
            parser.add_argument("--snapshot", required=True, help="digest from ori mr fix threads")
        if name == "defer":
            parser.add_argument("--finding", required=True, help="accepted, open finding ID")


def snapshot(scope, item, thread, notes):
    """Stable across previews, specific to the account, request, diff and discussion."""
    return digest([scope, item["iid"], item["version"], item["target_tip"], item["draft"],
                   thread["id"], thread.get("outdated"), notes])


def fix_snapshot(scope, iid, source, owned, discussions):
    # A restack changes the target tip, merge base and line anchors. Publication
    # pins the new target separately. Keep the original source and conversation.
    notes = {
        d["id"]: (d["status"], [(n["id"], n["author"]["id"], n["body"])
                                for n in d["notes"] if not n.get("system")])
        for d in discussions if d["id"] in owned
    }
    return digest([scope, iid, [source[k] for k in LINEAGE], source["head"], owned, notes])


def prepared_ref(iid, pin, target):
    return f"refs/ori-harness/autofix/{iid}/{digest([pin, target])}"


def update_prepared(args):
    iid = args.iid
    require(iid > 0, "expected a positive request number")
    project, api = mr_forge.open_forge(selection.checkout(args), "review")
    require(not author.assignment(project.name, api.scope, iid),
            "scheduled authors must use dispatcher results and publication")
    ref = prepared_ref(iid, args.fix_snapshot, args.target_tip)
    if args.previous or args.published is not None:
        resolve_commit(api.repo, args.previous)
    if args.head is not None:
        item = api.discussion_snapshot(iid)
        with mr_journal.reader(project.name) as db:
            current = Author(api, db).inspect_snapshot(iid, item)
        version = current["version"]
        require(not current["draft"] and current["prepared_ref"] == ref
                and version["source_repository"] == version["target_repository"],
                "author request changed")
        with mr_journal.request_lock(api.scope, iid):
            require_enabled(project.name, api.scope, iid)
            author.save_prepared(api.repo, ref, args.previous, args.head, current["target_tip"])
    else:
        item, _ = api.read(iid)
        require(item["state"] == "open" and not item["draft"]
                and item["source_repository"] == item["target_repository"]
                and item["author"]["id"] == api.user_id and item["head"] == args.published,
                "expected the confirmed publication")
        author.remove_prepared(api, project.name, iid, ref, args.previous, args.published)
    return dict(status="PASS", project=project.name, iid=iid, prepared_ref=ref, head=args.head)


@contextmanager
def deferral_guard(project, repo, mr, *, autofix):
    """Serialize an autonomous journal entry with revocation and review claims."""
    scheduled = author.scheduled()
    if not (scheduled or autofix):
        yield
        return
    iid = int(mr["mr"].rsplit("/", 1)[1])
    _, api = mr_forge.open_forge(repo, "review", expected=project)
    with mr_journal.request_lock(api.scope, iid):
        snapshot = api.discussion_snapshot(iid)
        with mr_journal.reader(project) as db:
            worker = Author(api, db)
            require(not worker.review_active(iid), "reviewer is active, retry after release")
            item = worker.inspect_snapshot(iid, snapshot)
        version = item["version"]
        require(not item["draft"] and item["web_url"].rstrip("/") == mr["mr"]
                and version["source_repository"] == version["target_repository"]
                and version["head"] == mr["head"]
                and any(t["id"] == mr["thread"] for t in item["threads"]),
                "expected the reviewed head and an open author thread on a ready request")
        if scheduled:
            work = author.assignment(project, api.scope, iid)
            require(work and work[1]["fix_snapshot"] == item["fix_snapshot"],
                    "author discussions changed before deferral")
        require_enabled(project, api.scope, iid)
        yield


def require_deferral(project, item, tid, identity):
    _, identity = store.local(project, identity)
    store.number(identity, "F")
    rows = query.select([identity], project=project)
    require(rows, "deferral requires an accepted open finding")
    base = project_sources.pin(project_sources.registry(), project)["base"]
    require(any(n["source"] == "mr" and n["assessments"][-1]["verdict"] == "confirmed"
                and n["thread"] == tid
                and n["mr"] == item["web_url"].rstrip("/") and n["head"] == item["version"]["head"]
                and n["base"] == base for n in rows[0]["observations"]),
            "finding lacks evidence for this thread, reviewed head and registered base")


def marked_reply(body, identity):
    # A reviewer reply can preserve a verdict. An author reply must prompt a fresh look.
    key = digest([identity, body])
    return f"{body}\n\n<!-- ori-mr-author:{key} -->"


class Author:
    def __init__(self, api, db):
        self.state = mr_journal.ReviewJournal(db, api.scope)
        self.db = db
        self.scope = api.scope
        self.api = api

    def inspect(self, iid, *, undo=None):
        snapshot = self.inspect_snapshot(iid, self.api.discussion_snapshot(iid), undo=undo)
        return dict(snapshot, review_active=self.review_active(iid))

    def inspect_snapshot(self, iid, item, *, undo=None):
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
        pin = fix_snapshot(self.scope, iid, item["version"], owned, item["discussions"])
        # A saved local result depends on the direct target as well as the
        # source and conversations. Starting or finishing a review alone is fine.
        ref = prepared_ref(iid, pin, item["target_tip"])
        prior = {}
        if undo:
            thread = next((d for d in item["discussions"] if d["id"] == undo["thread"]), None)
            require(thread and thread["notes"] and thread["notes"][-1]["id"] == undo["reply"]
                    and thread["status"] == ("resolved" if undo["resolved"] else "open"),
                    "could not confirm the author update")
            thread["notes"].pop()
            thread["status"] = "open"
            prior["before_reply"] = fix_snapshot(
                self.scope, iid, item["version"], owned, item["discussions"]
            )
        return dict(**prior, iid=iid, web_url=item["web_url"], version=item["version"],
                    draft=item["draft"],
                    account=user, target_tip=item["target_tip"], threads=threads, blocked=blocked,
                    fix_snapshot=pin,
                    prepared_ref=ref)

    def review_active(self, iid):
        claim = self.state.current_claim(iid)
        return bool(claim and claim[0] > time.time()) or self.state.active_elsewhere(iid)

    @mr_journal.mr_write
    def push(self, iid, expected, plan, send):
        """Serialize the live checks and push with reviewer writes.

        A new head invalidates the old review. Its owner still releases the claim.
        """
        # A forge may still advertise the old child diff after a parent push.
        # Check live branch metadata independently of the review diff.
        owned = mr_threads.registered(self.db, self.scope, iid)
        discussions = self.api.discussions(iid)
        item, _ = self.api.read(iid)
        require(item["iid"] == iid and item["state"] == "open" and not item["draft"]
                and item["author"]["id"] == self.api.user_id
                and item["source_repository"] == item["target_repository"]
                and item["source_branch"] == plan["source"]
                and item["target_branch"] == plan["target"]
                and item["head"] == plan["source_tip"],
                "publication does not match the pinned author request")
        require(fix_snapshot(self.scope, iid, item, owned, discussions) == expected,
                "request or discussions changed before publication")
        require_enabled(plan["local_project"], self.scope, iid)
        send()

    def checked(self, iid, tid, expected, body, deferral):
        item = self.inspect(iid)
        thread = next((t for t in item["threads"] if t["id"] == tid), None)
        require(thread, "expected an open registered agent thread without other participants")
        notes = thread["notes"]
        prior = snapshot(self.scope, item, thread, notes[:-1])
        sent = len(notes) > 1 and notes[-1]["body"] == marked_reply(body, deferral or prior)
        require(thread["snapshot"] == expected or (sent and prior == expected),
                "request or discussion changed, inspect it again")
        return item, notes[0]["id"], notes[-1]["id"] if sent else None

    @mr_journal.mr_write
    def respond(self, iid, tid, expected, body, project, finding=None, *, autofix=False):
        require(not self.review_active(iid), "reviewer is active, retry after release")
        # A rechecked deferral can reuse the same explanation after a push.
        # The snapshot and journal evidence must still match the live revision.
        if finding is not None:
            _, finding = store.local(project, finding)
        deferral = [self.scope, iid, tid, finding] if finding is not None else None
        item, root, reply = self.checked(iid, tid, expected, body, deferral)
        work = author.assignment(project, self.scope, iid)
        if work:
            require(item["fix_snapshot"] == work[1]["fix_snapshot"],
                    "author discussions changed before reply")
        if finding is not None:
            require_deferral(project, item, tid, finding)
        if work or autofix:
            require(not item["draft"], "autofix requires a ready request")
            require_enabled(project, self.scope, iid)
        if not reply:
            marked = marked_reply(body, deferral or expected)
            response = self.api.reply(iid, tid, marked)
            require(response.get("id") and not response.get("system")
                    and response["author"]["id"] == self.api.user_id and response["body"] == marked,
                    "could not confirm the author reply, inspect the thread")
            reply = response["id"]
        result = dict(iid=iid, thread=tid, reply=reply, resolved=False)
        if finding is not None:
            # The post may race a push, a new participant or a change to the journal.
            fresh, _, last = self.checked(iid, tid, expected, body, deferral)
            require(last == reply, "expected the approved reply at the end of the discussion")
            require_deferral(project, fresh, tid, finding)
            if work or autofix:
                require(not fresh["draft"], "autofix requires a ready request")
                require_enabled(project, self.scope, iid)
            resolved = self.api.resolve(iid, tid)
            require(resolved["id"] == tid and resolved["status"] == "resolved"
                    and mr_threads.owns({tid: root}, resolved, self.api.user_id),
                    "could not confirm the deferral, inspect the thread")
            result.update(resolved=True, finding=finding)
        if work:
            fresh = self.inspect(iid, undo=result)
            author.advance(work, project, self.scope, fresh)
            result["fix_snapshot"] = fresh["fix_snapshot"]
        return result


def run(args):
    try:
        require(args.iid > 0, "expected a positive request number")
        project, api = mr_forge.open_forge(selection.checkout(args), "review")
        if args.command == "threads":
            if args.autofix:
                require_enabled(project.name, api.scope, args.iid)
            item = api.discussion_snapshot(args.iid)
            with mr_journal.reader(project.name) as db:
                author = Author(api, db)
                result = author.inspect_snapshot(args.iid, item)
                result["review_active"] = author.review_active(args.iid)
        else:
            body = mr_forge.review_messages(project).format_reply(sys.stdin.read())
            with mr_journal.writer(project.name) as db:
                result = Author(api, db).respond(
                    args.iid, args.thread, args.snapshot, body, project.name,
                    getattr(args, "finding", None), autofix=args.autofix,
                )
        return dict(status="PASS", project=project.name, language=project.review_language, **result)
    except (ValueError, KeyError, TypeError) as exc:
        raise CheckError(str(exc)) from exc
