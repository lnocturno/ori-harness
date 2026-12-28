"""Plan one independent author assignment per tree of open requests."""

from collections import defaultdict

from ori.mr import inventory
from ori.mr import state as mr_journal
from ori.mr.observations import assess, needs_rebase


def stack(rows, *, strict=False):
    """Keep ambiguous rows visible in status, but never assign them for editing."""
    sources = defaultdict(list)
    for row in rows:
        if version := row.get("version"):
            sources[version["source_repository"], version["source_branch"]].append(row["iid"])
    if strict and any(len(ids) > 1 for ids in sources.values()):
        raise ValueError("multiple open requests for one source branch")
    children = defaultdict(list)
    for row in rows:
        parent = None
        if version := row.get("version"):
            matches = sources[version["target_repository"], version["target_branch"]]
            if len(matches) == 1 and (strict or matches[0] != row["iid"]):
                parent = matches[0]
        row["parent"] = parent
        children[parent].append(row)

    ordered = []
    seen = set()

    def visit(row):
        if row["iid"] in seen:
            return
        seen.add(row["iid"])
        ordered.append(row)
        for child in children[row["iid"]]:
            visit(child)

    for row in children[None]:
        visit(row)
    for row in rows:
        if row["iid"] not in seen:  # Break a cycle without losing requests.
            if strict:
                raise ValueError("cyclic request dependencies")
            row["parent"] = None
            visit(row)
    return ordered


def failed_ci(item):
    """Point the executor to failures on the assigned head and its test merge."""
    failed = {}
    head = item["ci"]
    if head and head["current"] and head["state"] == "failed":
        failed["head"] = dict(commit=head["commit"], url=head["url"])
    # Only head checks use current. attach_ci leaves unverified merges unknown.
    merge = item["synthetic_ci"]
    if merge and merge["state"] == "failed":
        failed["merge"] = dict(commit=merge["commit"], url=merge["url"])
    return failed


def assignments(state, data):
    """Keep related requests together even when only some can publish."""
    user = data["user_id"]
    rows = []
    for item in data["requests"]:
        if item["author"]["id"] != user or item["draft"]:
            continue
        version = item.get("version")
        target = item.get("target_tip")
        rebase = needs_rebase(version, target)
        if rebase is None:
            # A missing edge could split a single stack between two editors.
            reason = item.get("error", "unknown revision")
            raise ValueError(f"{item['reference']} {reason}")
        if version["source_repository"] != version["target_repository"]:
            continue
        assess(state, item, user, review_existing=False)
        threads = [d["id"] for d in item["discussions"]
                   if d["agent_created"] and d["status"] == "open" and not d["mixed"]]
        # A previous review or one already under way is enough to start work.
        # Keep untouched branches in the tree for dependency information only.
        reviewed = (item["checkpoint"] or {}).get("kind") == "reviewed"
        started = reviewed or bool(item["assignment"] or threads)
        reason = "blocked_missing_threads" if item["missing_agent_threads"] else item["reason"]
        rows.append(dict(iid=item["iid"], web_url=item["web_url"], version=version,
                         target_tip=target, needs_rebase=rebase, failed_ci=failed_ci(item),
                         threads=threads, reason=reason, review_started=started,
                         review_active=item["claim_expires_at"] is not None))

    groups = []
    heads = {}
    for row in stack(rows, strict=True):
        parent = row["parent"]
        if parent is None:
            groups.append([])
        elif row["target_tip"] != heads[parent]:
            row["reason"] = "target_moved"
        heads[row["iid"]] = row["version"]["head"]
        groups[-1].append(row)
    for group in groups:
        if any(row["review_started"] and (row["threads"] or row["needs_rebase"] or row["failed_ci"])
               for row in group):
            yield group


def discover(args):
    """Refresh once, then read the journal without taking a reviewer claim."""
    entries = inventory.registered(args.project)
    stacks, waiting, errors = [], [], []
    results = inventory.collect(entries, refresh=True, required=bool(args.project))
    for name, result, error in results:
        if error:
            errors.append(dict(project=name, error=error))
            continue
        root, project, data = result
        try:
            with mr_journal.reader() as db:
                state = mr_journal.ReviewJournal(db, data["scope"])
                groups = list(assignments(state, data))
            for group in groups:
                if not {"dev", "series", "check", "publish"}.issubset(project.capabilities):
                    raise ValueError("author work requires dev, series, check and publish")
                pending = {str(r["iid"]): r["reason"] for r in group
                           if r["reason"] in ("target_moved", "blocked_missing_threads")}
                if pending:
                    waiting.append(dict(project=name, root=group[0]["iid"], pending=pending))
                else:
                    stacks.append(dict(project=name, repository=str(root), forge=project.forge,
                                       account=data["user_id"], requests=group))
        except inventory.ERRORS as exc:
            errors.append(dict(project=name, error=str(exc)))
    return dict(status="INCOMPLETE" if errors else "PASS",
                stacks=stacks, waiting=waiting, errors=errors)
