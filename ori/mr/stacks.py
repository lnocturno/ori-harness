"""Plan one independent author assignment per tree of open requests."""

from collections import defaultdict

from ori.agents import codex, profiles
from ori.mr import inventory
from ori.mr import state as mr_journal
from ori.mr.observations import assess_requests


def rebase(row, ancestor):
    """A direct gap takes precedence over a rebase further up the stack."""
    if not row.get("version") or not row.get("target_tip") or row.get("published_head"):
        return dict(state="unknown")
    if row["version"]["base"] != row["target_tip"]:
        return dict(state="direct")
    if ancestor is not None:
        return dict(state="inherited", ancestor=ancestor)
    return dict(state="current")


def stack(rows, *, strict=False, order=None):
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

    def visit(siblings, ancestor=None):
        for row in siblings:
            row["rebase"] = rebase(row, ancestor)
        if order:
            order(siblings)
        for row in siblings:
            iid = row["iid"]
            seen.add(iid)
            ordered.append(row)
            if iid in children:
                status = row["rebase"]
                cause = iid if status["state"] == "direct" else status.get("ancestor")
                visit([child for child in children[iid] if child["iid"] not in seen], cause)

    visit(children[None])
    for row in rows:
        if row["iid"] not in seen:  # Break a cycle without losing requests.
            if strict:
                raise ValueError("cyclic request dependencies")
            row["parent"] = None
            visit([row])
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


def findings(item):
    return [d for d in item["discussions"]
            if d["agent_created"] and d["status"] == "open" and not d["mixed"]]


def assignments(data, selected, *, handled=None):
    """Keep related requests together even when only some can publish."""
    if not selected:
        return
    user = data["user_id"]
    rows = []
    for item in data["requests"]:
        if item["author"]["id"] != user or item["draft"]:
            continue
        version = item.get("version")
        target = item.get("target_tip")
        if not version or not target:
            # A missing edge could split a single stack between two editors.
            reason = item.get("error", "unknown revision")
            raise ValueError(f"{item['reference']} {reason}")
        if version["source_repository"] != version["target_repository"]:
            continue
        iid = item["iid"]
        covered = (handled or {}).get(iid, ())
        threads = []
        if iid in selected:
            threads = [d["id"] for d in findings(item) if d["id"] not in covered]
        rows.append(dict(iid=iid, web_url=item["web_url"], version=version,
                         target_tip=target, failed_ci=failed_ci(item) if iid in selected else {},
                         threads=threads, reason=item["reason"],
                         review_active=item["claim_expires_at"] is not None))

    groups = []
    parents = {}
    for row in stack(rows, strict=True):
        parent = parents.get(row["parent"])
        if parent is None:
            groups.append([])
        elif row["target_tip"] != parent["version"]["head"]:
            row["reason"] = "target_moved"
        # A parent update can require restacking every descendant. Keep
        # unaffected ancestors and sibling branches as dependencies only.
        row["actionable"] = row["iid"] in selected and bool(
            row["rebase"]["state"] == "direct" or row["failed_ci"]
            or row["threads"] or parent and parent["actionable"])
        parents[row["iid"]] = row
        groups[-1].append(row)
    for group in groups:
        if any(row["actionable"] for row in group):
            yield group


def discover(args):
    """Refresh once, then read the journal without taking a reviewer claim."""
    dispatch = codex.agent_options(profiles.load()["autofix"])
    entries = {name: entry for name, entry in inventory.registered(args.project).items()
               if entry.autofix and entry.autofix_requests}
    stacks, waiting, errors = [], [], []
    results = inventory.collect(entries, refresh=True, required=bool(args.project))
    for name, result, error in results:
        if error:
            errors.append(dict(project=name, error=error))
            continue
        root, project, data = result
        try:
            with mr_journal.reader(name) as db:
                state = mr_journal.ReviewJournal(db, data["scope"])
                assess_requests(state, data)
                groups = list(assignments(data, entries[name].selected(data["scope"])))
                for group in groups:
                    for row in group:
                        if not row["review_active"]:
                            row["review_active"] = state.active_elsewhere(row["iid"])
            for group in groups:
                if not {"dev", "series", "check", "publish"}.issubset(project.capabilities):
                    raise ValueError("author work requires dev, series, check and publish")
                pending = {str(r["iid"]): r["reason"] for r in group
                           if r["reason"] == "target_moved"}
                if pending:
                    waiting.append(dict(project=name, root=group[0]["iid"], pending=pending))
                else:
                    stacks.append(dict(project=name, repository=str(root), forge=project.forge,
                                       account=data["user_id"], requests=group))
        except inventory.ERRORS as exc:
            errors.append(dict(project=name, error=str(exc)))
    return dict(status="INCOMPLETE" if errors else "PASS",
                dispatch=dispatch, stacks=stacks, waiting=waiting, errors=errors)
