"""Derive review and author work from the same observation of each project."""

import json
from dataclasses import dataclass

from ori.mr import inventory, stacks
from ori.mr import state as journal
from ori.mr.dispatcher import supports_autofix
from ori.mr.model import LINEAGE, digest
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
    profile: dict | None = None
    plan_id: str | None = None

    def identities(self):
        return {(self.project, scope, iid) for scope, iid in self.remote_targets()}

    def remote_members(self):
        return {(self.scope, iid) for iid in self.members}

    def remote_targets(self):
        """Only editable branches conflict with reviews."""
        if self.kind == "review":
            return {(self.scope, self.iid)}
        return {(self.scope, iid) for iid, *_ in self.targets}


def polls(entry):
    return entry.reviews or (entry.autofix and bool(entry.autofix_requests))


def monitored(entry, own):
    return entry.reviews and (entry.include_own or not own)


def candidates(name, entry, project, data, state, *, ledger=None, errors=None):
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
            busy.add((name, scope, iid))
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
        # A reply can change the queue key during an unfinished plan.
        # Conversely, an explicit new review can reuse the same key.
        profile = plan_id = None
        if row["reason"] == "unfinished":
            saved = state.current_claim(iid)[1]
            plan_id = saved["plan_id"]
            profile = saved.get("profile")
        key = digest([scope, iid, version, follow_up, checkpoint])
        retry = (missing_reason(row["missing_agent_threads"])
                 if row["reason"] == "missing_threads" else None)
        reviews.append(Task("review", name, scope, iid, (iid,), version, key,
                            f"REVIEW {name} {prefix}{iid}", row["web_url"],
                            row["version"]["head"], retry_reason=retry, profile=profile,
                            plan_id=plan_id))

    if not entry.autofix:
        return reviews, [], busy

    # A missing edge makes the author graph unsafe to split. Independently
    # pinned reviews can still proceed.
    try:
        fixes = list(autofixes(name, project, data, ledger, entry.selected(scope)))
    except inventory.ERRORS as exc:
        if errors is None:
            raise
        errors.append(f"{name} autofix: {exc}")
        fixes = []
    return reviews, fixes, busy


def handled_threads(db, name, scope, item, feedback):
    """Credit only confirmed author results on the current branch and output head."""
    if db is None or not feedback:
        return set()
    row = db.execute("""
        SELECT w.pin,w.sha FROM author_work w JOIN attempts a ON a.id=w.job
        JOIN tasks t ON t.id=a.task WHERE t.project=? AND t.scope=? AND w.iid=?
        AND w.result IN ('published','no_changes') ORDER BY w.job DESC LIMIT 1
    """, (name, scope, item["iid"])).fetchone()
    if not row:
        return set()
    pin, sha = json.loads(row[0]), row[1]
    if not pin.get("feedback"):
        return set()
    current, original = item["version"], pin["version"]
    if ((sha or original["head"]) != current["head"]
            or any(original[k] != current[k] for k in LINEAGE)):
        return set()
    # A push consumes the original verdict. Only a fresh confirmation on
    # its output can reopen unchanged feedback. A no-op consumes that too.
    handled = set()
    for tid, (messages, remaining) in feedback.items():
        prior = pin["feedback"].get(str(tid))
        if prior and messages == prior[0] and (not remaining or not sha and remaining == prior[1]):
            handled.add(tid)
    return handled


def autofixes(name, project, data, ledger, selected):
    """Use the same stack identity at discovery and at worker start."""
    if not selected or not supports_autofix(project):
        return
    scope = data["scope"]
    prefix = "#" if project.forge == "github" else "!"
    rows = {r["iid"]: r for r in data["requests"]}
    feedback, handled = {}, {}
    for iid, item in rows.items():
        if (iid not in selected or item["author"]["id"] != data["user_id"]
                or item["draft"] or not item.get("version")):
            continue
        feedback[iid] = {d["id"]: [d["conversation"], d["remaining"]]
                         for d in stacks.findings(item)}
        handled[iid] = handled_threads(ledger, name, scope, item, feedback[iid])
    for group in stacks.assignments(data, selected, handled=handled):
        if any(r["reason"] == "target_moved" for r in group):
            continue
        root = group[0]
        members = tuple(r["iid"] for r in group)
        # A read-only sibling or descendant cannot reopen completed work.
        # Each editable branch pins its own immediate parent and target tip.
        inputs = []
        for r in group:
            r["feedback"] = feedback.get(r["iid"], {})
            if not r["actionable"]:
                continue
            item = rows[r["iid"]]
            threads = sorted((d["id"], d["fingerprint"], d["remaining"])
                             for d in stacks.findings(item))
            inputs.append([r["iid"], r["version"]["id"], r["parent"], r["target_tip"],
                           r["failed_ci"], threads])
        iid = root["iid"]
        job = Task("autofix", name, scope, iid, members, root["version"]["id"],
                   digest([scope, inputs]), f"AUTOFIX {name} {prefix}{iid}",
                   root["web_url"], root["version"]["head"],
                   tuple((r["iid"], r["version"]["id"], r["version"]["head"], r["parent"])
                         for r in group if r["actionable"]),
                   before_review=any(r["rebase"]["state"] == "direct" or r["failed_ci"]
                                     for r in group if r["actionable"]))
        yield job, group


def observe():
    """Fetch forge data before taking the queue write lock."""
    entries = {name: entry for name, entry in registry.load().projects.items() if polls(entry)}
    projects, errors = [], []
    for name, result, error in inventory.collect(entries, refresh=True, sync_monitored=True):
        if error or not result:
            errors.append(f"{name}: {error or 'no inventory'}")
            continue
        _, project, data = result
        projects.append((name, entries[name], project, data))
    return projects, errors


def evaluate(projects, scan_errors, *, ledger=None):
    """Read local claims only after the dispatcher has released stopped workers."""
    reviews, fixes, busy, errors = [], [], set(), list(scan_errors)
    for name, entry, project, data in projects:
        try:
            with journal.reader(name) as db:
                state = journal.ReviewJournal(db, data["scope"])
                if entry.reviews and not db.execute(
                    "SELECT 1 FROM initialized WHERE scope=?", (data["scope"],)
                ).fetchone():
                    raise ValueError("establish the review baseline with ori mr monitor scan")
                jobs, groups, claims = candidates(name, entry, project, data, state,
                                                  ledger=ledger, errors=errors)
            reviews.extend(jobs)
            fixes.extend(groups)
            busy.update(claims)
            errors.extend(f"{name} {row['iid']}: {row['error']}" for row in data["requests"]
                          if row.get("error"))
        except inventory.ERRORS as exc:
            errors.append(f"{name}: {exc}")
    if fixes:
        busy.update(journal.review_leases(errors))
    return reviews, fixes, busy, errors


class Reservations:
    """Share the same remote conflicts between selection and wait reporting."""

    def __init__(self, busy, active):
        self.occupied = set(busy)
        self.reviewing = {(scope, iid) for _, scope, iid in busy}
        self.fixing = set()
        self.trees = set()
        for task in active:
            self.reserve(task)

    def reserve(self, task):
        self.occupied.update(task.identities())
        if task.kind == "review":
            self.reviewing.update(task.remote_targets())
        else:
            self.fixing.update(task.remote_targets())
            self.trees.update(task.remote_members())

    def blocked_tree(self, task):
        return not task.remote_members().isdisjoint(self.trees)

    def blocked(self, task):
        if task.kind == "autofix":
            return self.blocked_tree(task) or not task.remote_targets().isdisjoint(self.reviewing)
        return ((task.scope, task.iid) in self.fixing
                or not task.identities().isdisjoint(self.occupied))


def select(ordered, busy, active, limits):
    """Reserve a whole tree for one author. Let already running reviews drain."""
    reserved = Reservations(busy, active)
    selected = []
    for ident, task in ordered:
        if reserved.blocked(task):
            continue
        if len(active) + len(selected) >= limits["total"]:
            break
        selected.append(ident)
        reserved.reserve(task)
    return selected
