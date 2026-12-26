"""Plan one independent author assignment per tree of open requests."""

from ori.mr import inventory, status
from ori.mr import state as mr_journal
from ori.mr.observations import assess


def assignments(state, data):
    """Use only the current author's ready branches and journaled findings."""
    user = data["user_id"]
    rows = []
    for item in data["requests"]:
        if item["author"]["id"] != user or item["draft"]:
            continue
        version = item.get("version")
        if not version or not item.get("target_tip"):
            # A missing edge could split a single stack between two editors.
            reason = item.get("error", "unknown revision")
            raise ValueError(f"{item['reference']} {reason}")
        if version["source_repository"] != version["target_repository"]:
            continue
        assess(state, item, user, review_existing=False)
        threads = [d["id"] for d in item["discussions"]
                   if d["agent_created"] and d["status"] == "open" and not d["mixed"]]
        rows.append(dict(iid=item["iid"], web_url=item["web_url"], version=version,
                         target_tip=item["target_tip"], threads=threads, reason=item["reason"]))

    groups = []
    heads = {}
    for row in status.stack(rows, strict=True):
        parent = row["parent"]
        if parent is None:
            groups.append([])
        elif row["target_tip"] != heads[parent]:
            row["reason"] = "target_moved"
        heads[row["iid"]] = row["version"]["head"]
        groups[-1].append(row)
    for group in groups:
        if any(row["threads"] for row in group):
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
                pending = {str(r["iid"]): r["reason"] for r in group if r["reason"] != "reviewed"}
                if pending:
                    waiting.append(dict(project=name, root=group[0]["iid"], pending=pending))
                else:
                    stacks.append(dict(project=name, repository=str(root), forge=project.forge,
                                       account=data["user_id"], requests=group))
        except inventory.ERRORS as exc:
            errors.append(dict(project=name, error=str(exc)))
    return dict(status="INCOMPLETE" if errors else "PASS",
                stacks=stacks, waiting=waiting, errors=errors)
