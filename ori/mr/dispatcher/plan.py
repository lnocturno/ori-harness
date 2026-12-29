"""Derive review and author work from the same observation of each project."""

from collections import Counter
from dataclasses import dataclass

from ori.mr import inventory, stacks
from ori.mr import state as journal
from ori.mr.dispatcher import supports_autofix
from ori.mr.model import digest
from ori.mr.observations import assess_requests
from ori.mr.threads import missing_reason
from ori.project import registry


@dataclass(frozen=True)
class Task:
    kind: str
    project: str
    scope: str
    iid: int
    members: tuple
    version: str
    key: str
    title: str
    url: str
    head: str
    targets: tuple = ()
    retry_reason: str | None = None
    before_review: bool = False

    def identities(self):
        return {(self.scope, iid) for iid in self.members}


def monitored(entry, own):
    return entry.reviews and (entry.include_own or not own)


def candidates(name, entry, project, data, state, *, errors=None):
    """Retain the monitor filters. Author work has a separate project scope."""
    scope = data["scope"]
    prefix = "#" if project.forge == "github" else "!"
    assess_requests(state, data, review_existing=entry.review_existing)
    reviews, busy = [], set()
    for row in data["requests"]:
        iid = row["iid"]
        if row["draft"] or row.get("error"):
            continue
        if row["claim_expires_at"]:
            busy.add((scope, iid))
        own = row["author"]["id"] == data["user_id"]
        if not monitored(entry, own) or not row["review_needed"]:
            continue
        version = row["version"]["id"]
        # Progress in a partial round is not new work. A follow-up on the same
        # revision can be prompted by a reply or a missing completion note.
        follow_up = None
        if row["action"] == "follow_up":
            follow_up = sorted((d["id"], d["fingerprint"]) for d in row["discussions"]
                               if d["agent_created"])
        # A later disappearance can look identical to an earlier, completed follow-up.
        checkpoint = (row["checkpoint"] or {}).get("reviewed_at")
        key = digest([scope, iid, version, row["action"], follow_up, checkpoint])
        retry = (missing_reason(row["missing_agent_threads"])
                 if row["reason"] == "missing_threads" else None)
        reviews.append(Task("review", name, scope, iid, (iid,), version, key,
                            f"REVIEW {name} {prefix}{iid}", row["web_url"],
                            row["version"]["head"], retry_reason=retry))

    if not entry.autofix:
        return reviews, [], busy

    # A missing edge makes the author graph unsafe to split. Independently
    # pinned reviews can still proceed.
    try:
        fixes = list(autofixes(name, project, data))
    except inventory.ERRORS as exc:
        if errors is None:
            raise
        errors.append(f"{name} autofix: {exc}")
        fixes = []
    return reviews, fixes, busy


def autofixes(name, project, data):
    """Use the same stack identity at discovery and at worker start."""
    if not supports_autofix(project):
        return
    scope = data["scope"]
    prefix = "#" if project.forge == "github" else "!"
    rows = {r["iid"]: r for r in data["requests"]}
    for group in stacks.assignments(data):
        if any(r["reason"] == "target_moved" for r in group):
            continue
        root = group[0]
        members = tuple(r["iid"] for r in group)
        # Ignore reservations and ages when recognizing a completed stack.
        inputs = []
        for r in group:
            item = rows[r["iid"]]
            threads = sorted((d["id"], d["fingerprint"]) for d in item["discussions"]
                             if d["id"] in r["threads"])
            inputs.append([r["iid"], r["version"]["id"], r["target_tip"],
                           r["failed_ci"], threads, r["actionable"]])
        iid = root["iid"]
        job = Task("autofix", name, scope, iid, members, root["version"]["id"],
                   digest([scope, inputs]), f"AUTOFIX {name} {prefix}{iid}",
                   root["web_url"], root["version"]["head"],
                   tuple((r["iid"], r["version"]["id"], r["version"]["head"], r["parent"])
                         for r in group if r["actionable"]),
                   before_review=any(r["rebase"]["state"] == "direct" or r["failed_ci"]
                                     for r in group))
        yield job, group


def observe():
    """Fetch forge data before taking the queue write lock."""
    entries = {name: entry for name, entry in registry.load().projects.items()
               if entry.reviews or entry.autofix}
    projects, errors = [], []
    for name, result, error in inventory.collect(entries, refresh=True, sync_monitored=True):
        if error or not result:
            errors.append(f"{name}: {error or 'no inventory'}")
            continue
        _, project, data = result
        projects.append((name, entries[name], project, data))
    return projects, errors


def evaluate(projects, scan_errors):
    """Read local claims only after the dispatcher has released stopped workers."""
    reviews, fixes, busy, errors = [], [], set(), list(scan_errors)
    for name, entry, project, data in projects:
        try:
            with journal.reader() as db:
                state = journal.ReviewJournal(db, data["scope"])
                if entry.reviews and not db.execute(
                    "SELECT 1 FROM initialized WHERE scope=?", (data["scope"],)
                ).fetchone():
                    raise ValueError("establish the review baseline with ori mr monitor scan")
                jobs, groups, claims = candidates(name, entry, project, data, state, errors=errors)
            reviews.extend(jobs)
            fixes.extend(groups)
            busy.update(claims)
            errors.extend(f"{name} {row['iid']}: {row['error']}" for row in data["requests"]
                          if row.get("error"))
        except inventory.ERRORS as exc:
            errors.append(f"{name}: {exc}")
    return reviews, fixes, busy, errors


def select(ordered, busy, active, limits):
    """Reserve a whole tree for one author. Let already running reviews drain."""
    counts = Counter(j.kind for j in active)
    occupied = set(busy)
    for task in active:
        occupied.update(task.identities())
    selected = []
    for ident, task in ordered:
        members = task.identities()
        conflict = not members.isdisjoint(occupied)
        if task.kind == "autofix":
            occupied.update(members)
        if conflict or counts[task.kind] >= limits[task.kind]:
            continue
        if len(active) + len(selected) >= limits["total"]:
            break
        selected.append(ident)
        occupied.update(members)
        counts[task.kind] += 1
    return selected
