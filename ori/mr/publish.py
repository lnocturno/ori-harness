"""Validate the local range and publication evidence shared by both forges."""

import fcntl
import json
import sqlite3
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

from ori.agents import chats as agent_chats
from ori.branch.operations import require_free_target
from ori.common.git import CheckBlocked, CheckError, git, git_predicate
from ori.mr import chats
from ori.mr import state as mr_journal
from ori.mr.autofix import require_enabled
from ori.mr.dispatcher import author
from ori.mr.fix import Author
from ori.mr.forge.bind import open_forge
from ori.mr.forge.origin import publication_origin
from ori.mr.model import PublicationForge
from ori.project import registry, selection
from ori.report.verify import check_report
from ori.snapshot.history import changed_gitlinks, require_module_history, require_source_history
from ori.snapshot.worktree import resolve_commit


def local_source(repo, source, target, head, topic=None):
    if source is None:
        source = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    for branch in (source, target, topic):
        if branch is None:
            continue
        if branch.startswith("-") or git(repo, "check-ref-format", f"refs/heads/{branch}",
                                         check=False).returncode:
            raise CheckError(f"invalid branch: {branch}")
    tip = git(repo, "rev-parse", "--verify", f"refs/heads/{topic or source}").stdout.strip()
    if head is not None and resolve_commit(repo, head) != tip:
        raise CheckError("local source branch moved")
    return source, tip


def free_source_ref(repo, source):
    require_free_target(repo, None, source)
    ref = f"refs/heads/{source}"
    if git_predicate(repo, "symbolic-ref", "--quiet", ref):
        raise CheckError(f"expected a direct branch ref: {ref}")
    return ref


def autofix_source(repo, source):
    """Pin local state independently. A previous autofix only moved the remote."""
    ref = free_source_ref(repo, source)
    local = git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
    if local.returncode not in (0, 1):
        raise CheckError(f"cannot inspect local branch {source}")
    return local.stdout.strip()


def check_autofix_tracking(repo):
    """Git also writes tracking refs from remote.origin.fetch after a push."""
    specs = git(repo, "config", "--null", "--get-all", "remote.origin.fetch", check=False)
    if specs.returncode not in (0, 1):
        raise CheckBlocked("cannot inspect remote.origin.fetch")
    for spec in specs.stdout.split("\0"):
        destination = spec.partition(":")[2]
        if destination and not destination.startswith("refs/remotes/"):
            raise CheckError("autofix expects remote.origin.fetch targets under refs/remotes/")


def series_base(repo, tip, remote_target):
    bases = git(repo, "merge-base", "--all", tip, remote_target).stdout.splitlines()
    if len(bases) != 1:
        raise CheckError("source and target need a unique merge base")
    base = bases[0]
    require_source_history(repo, base, tip)
    trees = git(repo, "rev-parse", f"{base}^{{tree}}", f"{tip}^{{tree}}").stdout.splitlines()
    if trees[0] == trees[1]:
        raise CheckError("empty publication diff")
    return base


def verify_remote_gitlinks(repo, base, head, origin):
    repo = Path(git(repo, "rev-parse", "--show-toplevel").stdout.rstrip("\n"))
    for commit, links in changed_gitlinks(repo, base, head):
        verify_commit_gitlinks(repo, commit, origin, links)


def verify_commit_gitlinks(repo, commit, origin, links):
    # Fetch from this patch's declared URLs without reusing another remote's objects.
    with tempfile.TemporaryDirectory() as tmp:
        checkout = Path(tmp)
        git(repo, "clone", "--shared", "--no-checkout", "--", str(repo.resolve()), tmp)
        git(checkout, "remote", "set-url", "origin", origin)
        git(checkout, "update-ref", "--no-deref", "HEAD", commit)
        git(checkout, "read-tree", commit)
        git(checkout, "checkout-index", "--", ".gitmodules")
        for path, oid in links:
            try:
                git(checkout, "--literal-pathspecs", "submodule", "update", "--checkout",
                    "--init", "--recursive", "--", path)
                if git(checkout / path, "rev-parse", "HEAD").stdout.strip() != oid:
                    raise CheckBlocked("submodule was not checked out")
            except CheckBlocked as exc:
                message = f"{commit}: cannot obtain submodule {path} at {oid}: {exc}"
                raise CheckBlocked(message) from exc
        require_module_history(checkout, commit, links)


def remote_tips(repo, source, target):
    refs = [f"refs/heads/{name}" for name in (source, target)]
    rows = git(repo, "ls-remote", "--refs", "origin", *refs).stdout.splitlines()
    tips = {}
    for row in rows:
        sha, ref = row.split("\t")
        if ref not in refs or ref in tips:
            raise CheckError(f"unexpected remote ref: {ref}")
        tips[ref] = sha
    if refs[1] not in tips:
        raise CheckError(f"missing target branch {target}")
    return tips.get(refs[0]), tips[refs[1]]


def source_mr(api: PublicationForge, source, target):
    match = None
    for row in api.source_requests(source):
        if row["source_branch"] != source:
            continue
        if row["source_project_id"] is None:
            raise CheckError(f"unknown source repository for {row['web_url']}")
        if row["source_project_id"] != api.project_id:
            continue
        if row["target_project_id"] != api.project_id or row["target_branch"] != target:
            raise CheckError(f"source branch already has another target: {row['web_url']}")
        if match:
            raise CheckError("multiple open requests for the source branch")
        match = row
    return match


def read_pinned_mr(api: PublicationForge, iid, plan):
    deadline = time.monotonic() + api.diff_wait
    while True:
        row = api.publication(iid, plan["target_tip"])
        if (row["iid"] != iid or row["state"] != "open"
                or row["source_project_id"] != plan["project_id"]
                or row["target_project_id"] != plan["project_id"]
                or row["source_branch"] != plan["source"]
                or row["target_branch"] != plan["target"]):
            raise CheckError(f"{row['web_url']}: request changed project, branch or state")
        if row["head"] == plan["head"] and row["base"] == plan["base"]:
            return row
        if time.monotonic() >= deadline:
            raise CheckError(f"{row['web_url']}: expected {plan['base']}..{plan['head']}, "
                             f"observed {row['base']}..{row['head']}")
        time.sleep(1)


def prepare(api, local_project, source, target, head=None, *, topic=None):
    repo = api.repo
    if topic is not None and (not source or topic in (source, target)):
        raise CheckError("autofix requires an explicit source and a separate topic")
    source, head = local_source(repo, source, target, head, topic)
    registry.verify_owner(local_project, repo, head)
    if source == target:
        raise CheckError("source and target are the same branch")
    publication_origin(repo, api.matches_origin)
    remote = f"refs/remotes/origin/{target}"
    if topic is not None:
        check_autofix_tracking(repo)
    git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
        "origin", f"+refs/heads/{target}:{remote}")
    source_tip, target_tip = remote_tips(repo, source, target)
    if git(repo, "rev-parse", "--verify", remote).stdout.strip() != target_tip:
        raise CheckError("target moved during preparation")
    base = series_base(repo, head, target_tip)
    trees = git(repo, "rev-parse", f"{target_tip}^{{tree}}", f"{head}^{{tree}}").stdout.splitlines()
    if trees[0] == trees[1]:
        raise CheckError("target already has the source tree")
    existing = source_mr(api, source, target)
    if existing and not source_tip:
        raise CheckError("the open request has no remote source branch")
    candidate = {}
    if topic is not None:
        if not existing:
            raise CheckError("autofix requires an existing request")
        candidate = dict(autofix_topic=topic, local_tip=autofix_source(repo, source))
    return dict(local_project=local_project, scope=api.scope, host=api.host,
                project=api.project, project_id=api.project_id,
                source=source, target=target, base=base, head=head,
                source_tip=source_tip, target_tip=target_tip,
                existing=existing["iid"] if existing else None, **candidate)


def check_refs(api, plan, expected):
    publication_origin(api.repo, api.matches_origin)
    source, target = remote_tips(api.repo, plan["source"], plan["target"])
    if target != plan["target_tip"]:
        raise CheckBlocked("remote target moved during publication")
    if source != expected:
        raise CheckBlocked("remote source branch moved during publication")


def pinned_request(api, plan):
    row = source_mr(api, plan["source"], plan["target"])
    if (row["iid"] if row else None) != plan["existing"]:
        raise CheckError("open request changed since preparation")
    return row


def evidence(api, plan, request):
    branch = plan.get("autofix_topic", plan["source"])
    result = check_report(api.repo, Path(request["folder"]), plan["head"], branch,
                          base=plan["base"], for_publication=True)
    if result["status"] != "PASS":
        raise CheckError(f"required project checks failed: {result['report']}")
    return result


def confirm(api, plan, request, iid, action, *, read_only=False, autofix=False):
    def matches(key):
        expected = request[key].replace("\r\n", "\n").rstrip()
        return row[key].replace("\r\n", "\n").rstrip() == expected

    def require_text():
        if not (matches("title") and matches("description")):
            raise CheckError(f"{row['web_url']}: title or description differs from request")

    row = read_pinned_mr(api, iid, plan)
    if not read_only:
        if row.get("squash"):
            # Selection can change while GitLab prepares the post-push diff.
            guard = mr_journal.request_lock(api.scope, iid) if autofix else nullcontext()
            with guard:
                if autofix:
                    if row["draft"]:
                        raise CheckError(f"{row['web_url']}: request returned to draft")
                    require_enabled(plan["local_project"], api.scope, iid)
                api.disable_squash(iid)
            row = read_pinned_mr(api, iid, plan)
        if action == "reused" and "title" in request:
            changes = {key: request[key] for key in ("title", "description") if not matches(key)}
            if changes:
                check_refs(api, plan, plan["head"])
                api.update_text(row, changes)
                row = read_pinned_mr(api, iid, plan)
        if row["draft"] and request["ready"] and action == "reused":
            # Confirm the new diff and any requested text before notifying reviewers.
            if "title" in request:
                require_text()
            check_refs(api, plan, plan["head"])
            api.set_draft(iid, False)
            row = read_pinned_mr(api, iid, plan)
    if row["draft"] != request["draft"] or row.get("squash", False) is not False:
        raise CheckError(f"{row['web_url']}: unexpected draft or squash state")
    checked = evidence(api, plan, request)
    check_refs(api, plan, plan["head"])

    result = dict(status="PASS", url=row["web_url"], head=plan["head"], base=plan["base"],
                  report=checked["report"], action=action, draft=row["draft"])
    if "autofix_topic" in plan:
        # A concurrent checkout can start after any worktree scan without changing
        # the old SHA. Even a compare-and-swap could leave its index out of sync.
        result["source_warning"] = f"autofix left local branch {plan['source']} untouched"
    if checked.get("checked_head", plan["head"]) != plan["head"]:
        result["checked_head"] = checked["checked_head"]
    if plan["existing"] is None or "title" in request:
        require_text()
        result.update(title_matches=True, description_matches=True)
    if chat := request.get("chat"):
        try:
            registry.verify_owner(plan["local_project"], api.repo, plan["head"])
            chats.remember(plan["local_project"], plan["scope"], chat, iid)
        except (CheckError, OSError, sqlite3.Error, ValueError) as exc:
            result["chat_warning"] = f"could not save the local chat link: {exc}"
    return result


def verify(api, plan, attempt):
    saved = json.loads(attempt.read_text())
    if (saved["plan"] != plan or plan["host"] != api.host or plan["project"] != api.project
            or plan["project_id"] != api.project_id or plan["scope"] != api.scope):
        raise CheckError("publication plan or project changed")
    if "autofix_topic" in plan:
        # The attempt can also describe a rejected push. Check before waiting for a diff.
        check_refs(api, plan, plan["head"])
    row = source_mr(api, plan["source"], plan["target"])
    if not row or (plan["existing"] is not None and row["iid"] != plan["existing"]):
        raise CheckError("cannot confirm the expected open request")
    action = "reused" if plan["existing"] is not None else "recovered"
    work = author.guard(api, plan)
    if work and saved["request"].get("author_job") != work[0]:
        raise CheckError("publication attempt belongs to a different assignment")
    result = confirm(api, plan, saved["request"], row["iid"], action, read_only=True)
    return confirmed_work(api, plan, work, result)


def confirmed_work(api, plan, work, result):
    if work:
        result["member_result"] = "published"
        if warning := author.published(api, plan, work):
            result["ref_warning"] = warning
    return result


def publish(api, plan, *, attempt, folder, title=None, description_file=None, draft=None,
            rewrite_from=None, fix_snapshot=None):
    if attempt.exists():
        raise CheckBlocked("already attempted, use ori mr publish verify with this plan")
    work = author.guard(api, plan, fix_snapshot)
    if work:
        fix_snapshot = work[1]["fix_snapshot"]
    topic = plan.get("autofix_topic")
    if (topic is not None) != (fix_snapshot is not None):
        raise CheckError("autofix requires both an isolated topic and a guarded submission")
    has_text = title is not None or description_file is not None
    if fix_snapshot is not None and (not plan["existing"] or draft is not None or has_text):
        raise CheckError("author fixes require an existing request without draft or text changes")
    if fix_snapshot is not None and plan["base"] != plan["target_tip"]:
        raise CheckError("rebase the author update onto the pinned target before publishing")
    if rewrite_from is not None and (not plan["existing"] or rewrite_from != plan["source_tip"]):
        raise CheckError("rewrite requires the pinned source tip of an open request")
    request = dict(ready=draft is False, folder=str(folder.resolve()))
    if work:
        request["author_job"] = work[0]
    if plan["existing"] is None or has_text:
        if not title or not title.strip() or description_file is None:
            raise CheckError("request text requires a nonempty --title and --description-file")
        if api.draft_prefix and api.draft_prefix.match(title.lstrip()):
            raise CheckError("omit the draft marker from --title, use --draft to change state")
        request.update(title=title, description=description_file.read_text())

    repo = api.repo
    source, target, head = plan["source"], plan["target"], plan["head"]
    current = prepare(api, plan["local_project"], source, target, head, topic=topic)
    if topic is not None and current["local_tip"] != plan["local_tip"]:
        raise CheckError("local source branch changed since preparation")
    if any(plan[key] != current[key] for key in ("host", "project", "project_id", "scope", "base")):
        raise CheckError("origin project, account or merge base changed")
    if current["existing"] != plan["existing"]:
        raise CheckError("open request changed since preparation")
    if current["target_tip"] != plan["target_tip"]:
        raise CheckError("remote target moved since preparation")
    previous = current["source_tip"]
    if previous not in (plan["source_tip"], head):
        raise CheckBlocked("remote source branch moved since preparation")
    origin = publication_origin(repo, api.matches_origin)
    verify_remote_gitlinks(repo, plan["base"], head, origin)
    if chat := agent_chats.current():
        request["chat"] = dict(provider=chat.provider, thread_id=chat.thread_id)

    def save_attempt():
        with attempt.open("x") as stream:
            json.dump(dict(plan=plan, request=request), stream)

    def ready(expected):
        evidence(api, plan, request)
        row = pinned_request(api, plan)
        check_refs(api, plan, expected)
        local_source(repo, source, target, head, topic)
        return row

    row = ready(previous)
    if fix_snapshot is not None and (row["draft"] or previous == head):
        raise CheckError("expected a ready request with an unpublished fix")
    if row and draft is True and not row["draft"]:
        api.set_draft(row["iid"], True)
        row = ready(previous)
        if not row["draft"]:
            raise CheckError(f"{row['web_url']}: could not confirm Draft before push")
    desired = draft if draft is not None else bool(row and row["draft"])
    request["draft"] = desired
    if previous != head:
        ref = f"refs/heads/{source}"

        def send():
            if fix_snapshot is not None:
                if work and author.guard(api, plan, fix_snapshot) != work:
                    raise CheckError("author assignment changed before push")
                check_refs(api, plan, previous)
                local_source(repo, source, target, head, topic)
                # Check the local pin without ever writing the source branch.
                free_source_ref(repo, source)
                git(repo, "update-ref", "--no-deref", "--stdin",
                    stdin=f'verify {ref} "{plan["local_tip"]}"\n')
                check_autofix_tracking(repo)
                # Even a failed transport can leave the remote at the new head.
                save_attempt()
                # Editing the project pause setting does not take the request lock.
                require_enabled(plan["local_project"], api.scope, plan["existing"])
            guarded = rewrite_from or fix_snapshot
            lease = [f"--force-with-lease={ref}:{previous}"] if guarded else []
            git(repo, "push", "--no-follow-tags", "--recurse-submodules=no", *lease,
                "origin", f"{head}:{ref}")

        if fix_snapshot is None:
            send()
        else:
            if not rewrite_from and not git_predicate(
                repo, "merge-base", "--is-ancestor", previous, head
            ):
                raise CheckError("non-fast-forward fix requires --rewrite-from")
            with mr_journal.writer(plan["local_project"]) as db:
                Author(api, db).push(row["iid"], fix_snapshot, plan, send)
        row = ready(head)
    if fix_snapshot is None:
        save_attempt()
    action = "reused"
    if row is None:
        try:
            row = api.create_mr(source, target, request["title"], request["description"], desired)
            action = "created"
        except (subprocess.SubprocessError, ValueError, OSError, KeyError, TypeError):
            row = source_mr(api, source, target)
            if not row:
                message = "creation unconfirmed, run ori mr publish verify --plan PLAN"
                raise CheckBlocked(message) from None
            action = "recovered"
    result = confirm(api, plan, request, row["iid"], action, autofix=fix_snapshot is not None)
    return confirmed_work(api, plan, work, result)


def run(args):
    """Keep the plan locked through publication or readback of its recorded attempt."""
    try:
        if args.command == "prepare" and args.project is not None and args.source is None:
            raise CheckError("specify --source BRANCH with --project")
        project, api = open_forge(selection.checkout(args), "publish")
        if args.command == "prepare":
            target = args.target if args.target is not None else project.base_branch
            plan = prepare(api, project.name, args.source, target, args.head,
                           topic=args.autofix_topic)
            return dict(status="PASS", **plan, guide=project.guide("publish"),
                        required_check=project.required_check)

        with args.plan.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            plan = json.load(stream)
            if plan["status"] != "PASS":
                raise CheckError("expected a successful ori mr publish prepare --json plan")
            if plan["local_project"] != project.name or plan["scope"] != api.scope:
                raise CheckError("publication project or account changed")
            if plan["required_check"] != project.required_check:
                raise CheckError("publication policy changed")
            attempt = args.plan.with_name(args.plan.name + ".attempt")
            if args.command == "verify":
                return verify(api, plan, attempt)
            return publish(api, plan, attempt=attempt, folder=args.report_dir, draft=args.draft,
                           title=args.title, description_file=args.description_file,
                           rewrite_from=args.rewrite_from, fix_snapshot=args.fix_snapshot)
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise CheckError(f"invalid publication data: {exc}") from exc
