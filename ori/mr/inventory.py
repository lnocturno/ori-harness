"""Share disposable project observations across personal views and queue workers."""

import fcntl
import json
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from ori.common.git import CheckBlocked, CheckError, git, main_checkout
from ori.journal import database
from ori.mr import state, threads
from ori.mr.forge import bind
from ori.mr.model import InventoryForge, digest
from ori.mr.observations import compact
from ori.mr.review.revision import identify
from ori.project import registry as project_registry
from ori.project.inventory import Target
from ori.storage import paths

ERRORS = (CheckBlocked, CheckError, OSError, ValueError, KeyError, TypeError, sqlite3.Error,
          subprocess.SubprocessError)
MAX_AGE = 60


def observation_times(row, previous, now):
    """Keep the first observation of each queue input across inventory refreshes."""
    clocks = {}
    same = previous and all(row.get(k) == previous.get(k) for k in ("version", "draft", "error"))
    fields_by_clock = {"revision": (), "discussions": ("discussions",)}
    if not row.get("version") and row.get("target_tip"):
        fields_by_clock["diff"] = ("target_tip",)
    for name, fields in fields_by_clock.items():
        unchanged = same and all(row.get(k) == previous.get(k) for k in fields)
        clocks[name] = previous.get("observed_since", {}).get(name, now) if unchanged else now
    return clocks


def journal_inputs(project, scope, requests):
    """Only roots registered before the discussion read can be confirmed missing."""
    with database.connect(project) as db:
        if db is None:
            return {}, {}
        journal = state.ReviewJournal(db, scope)
        return ({r["iid"]: threads.registered(db, scope, r["iid"]) for r in requests},
                {r["iid"]: journal.progress(r["iid"]) for r in requests})


def fetch(api: InventoryForge, project, *, everyone, previous=None):
    rows = api.list_open()
    # The listing authenticates the account. Preserve broader coverage only
    # when refreshing that same account and project.
    bases = {}
    prior = {}
    if previous and previous["scope"] == api.scope:
        everyone = everyone or previous["everyone"]
        for row in previous["requests"]:
            prior[row["iid"]] = row
            if (version := row.get("version")) and row.get("target_tip"):
                bases[row["target_tip"], version["head"]] = version["base"]
    requests = [r for r in rows if everyone or r["author"]["id"] == api.user_id]
    roots, previous_work = journal_inputs(project, api.scope, requests)
    records = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        # Only the inventory may consult previous results. Never seed the
        # review client's live merge-base cache from the disposable store.
        # A review may finish while another request in this batch is still loading.
        observed_at = time.time()
        jobs = list(api.batch(requests, pool.submit, bases))
        for listed, pin, notes in jobs:
            record = {k: listed[k] for k in ("iid", "author", "draft", "title", "web_url")}
            record.update(reference=api.reference(listed["iid"]), approved=None,
                          created_at=listed.get("created_at"))
            try:
                item = pin.result()
                if item["state"] != "open":
                    continue
                if item["iid"] != listed["iid"] or item["author"]["id"] != listed["author"]["id"]:
                    raise ValueError("request changed during inventory")
                item["discussions"] = notes.result()
                if previous_work.get(item["iid"]):
                    identify(item, api.repo, previous_work[item["iid"]], prior.get(item["iid"]))
                record.update(compact(item))
                known = roots.get(item["iid"], {})
                absent = known.keys() - {d["id"] for d in record["discussions"]
                                         if threads.owns(known, d, api.user_id)}
                if absent:
                    record["missing_at_scan"] = sorted(absent)
                try:
                    record["approved"] = api.approved(item)
                except ERRORS as error:
                    record["warning"] = f"approvals: {error}"
            except ERRORS as error:
                record["error"] = str(error)
            record["observed_since"] = observation_times(record, prior.get(record["iid"]),
                                                         int(observed_at))
            records.append(record)
    return dict(project=api.project, scope=api.scope, user_id=api.user_id, requests=records,
                everyone=everyone, observed_at=observed_at, updated_at=time.time())


class Inventory:
    """One local binding, one writer. Readers can use the last complete list during sync."""

    def __init__(self, root, project):
        if (root / ".git").is_file():
            root = main_checkout(root)
        ref = project_registry.binding_ref(project.name, root, project.base_branch)
        revision = project_registry.branch_revision(root, ref)
        project_registry.verify_owner(project.name, root, revision)
        self.root = root
        self.project = project
        origin = git(root, "remote", "get-url", "origin", check=False).stdout.strip()
        self.key = digest([str(root), project.name, project.forge,
                           project.github_repository, origin])
        self.path = paths.inventory(project.name)
        self.directory = self.path.parent

    def read(self):
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='projects'").fetchone():
                return None
            row = db.execute("SELECT payload FROM projects WHERE binding=?", (self.key,)).fetchone()
            return json.loads(row[0]) if row else None

    def save(self, data):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS projects "
                       "(binding TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("INSERT OR REPLACE INTO projects VALUES (?, ?)",
                       (self.key, json.dumps(data)))

    def load(self, *, everyone, refresh=False, worker=None):
        """A worker only accepts recent observations from its authenticated account."""
        started = time.time()

        def usable(data):
            if not data or (everyone and not data["everyone"]):
                return False
            if worker is not None and data["scope"] != worker.scope:
                return False
            return True

        def ready(data):
            if not usable(data):
                return False
            if worker is not None:
                return 0 <= time.time() - data["updated_at"] < MAX_AGE and not data.get("error")
            return not refresh or (not data.get("error")
                                   and started <= data["updated_at"] <= time.time())

        data = self.read()
        if ready(data):
            return data
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / self.key).open("a") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | (fcntl.LOCK_NB if worker else 0))
            except BlockingIOError:
                # A concurrent poll owns this refresh. Continue with the next project.
                return None
            data = self.read()
            if ready(data):
                return data
            api = worker
            try:
                api = worker or bind.client(self.root, self.project, inventory=True)
                result = fetch(api, self.project.name, everyone=everyone, previous=data)
            except ERRORS as error:
                if not usable(data) or (api and api.scope and api.scope != data["scope"]):
                    raise
                # Preserve the last successful observation time, including on repeated failures.
                result = dict(data, error=str(error))
                if worker:
                    self.save(result)
                    raise
            self.save(result)
            return result


def age(data):
    elapsed = time.time() - data["updated_at"]
    seconds = max(0, int(elapsed))
    return dict(updated_at=data["updated_at"], age_seconds=seconds,
                stale=not 0 <= elapsed < MAX_AGE or bool(data.get("error")))


def registered(project):
    entries = project_registry.load().projects
    if not project:
        return entries
    if project not in entries:
        raise CheckError(f"unknown project: {project}")
    return {project: entries[project]}


def sync(args):
    """Report refresh failures across the entire requested scope, including other authors."""
    groups = []
    entries = registered(args.project)
    for name, result, error in collect(entries, refresh=True, sync_monitored=True,
                                       required=bool(args.project)):
        errors = [error] if error else []
        group = dict(name=name, errors=errors, observed=None)
        if result:
            _, project, data = result
            group.update(forge=project.forge, account=data["user_id"], **age(data),
                         observed=len(data["requests"]))
            for item in data["requests"]:
                if failure := item.get("error") or item.get("warning"):
                    errors.append(f"{item['reference']} {failure}")
        groups.append(group)
    incomplete = any(group["errors"] for group in groups)
    return dict(status="INCOMPLETE" if incomplete else "PASS", projects=groups)


def collect(entries, *, refresh=False, queue=False, sync_monitored=False,
            required=False, local=False):
    """Read projects concurrently and return in registry order. Keep errors project-local."""
    def read(name, entry):
        root = entry.checkout()
        project = Target(name, entry).project(root)
        if project is None or "review" not in project.capabilities:
            if required or queue:
                raise CheckError(f"{name} does not support review")
            return None
        cache = Inventory(root, project)
        everyone = queue or (sync_monitored and entry.reviews)
        if local:
            data = cache.read()
            if not data or (everyone and not data["everyone"]):
                raise ValueError("no local inventory for this view, use --refresh")
        else:
            data = cache.load(everyone=everyone, refresh=refresh)
        return root, project, data

    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {name: pool.submit(read, name, entry) for name, entry in entries.items()}
        for name, job in jobs.items():
            try:
                result = job.result()
            except ERRORS as error:
                yield name, None, str(error)
                continue
            if result:
                yield name, result, result[2].get("error")
