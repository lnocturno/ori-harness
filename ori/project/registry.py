"""Local project checkouts shared by harness workflows."""

import os
import re
import sqlite3
import subprocess
import tomllib
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from ori.common.git import CheckBlocked, git, main_checkout
from ori.storage import paths


@dataclass(frozen=True)
class LocalProject:
    repository: Path
    review: str = "off"
    autofix: bool = False
    review_existing: bool = False
    ref: str | None = None
    autofix_requests: frozenset[tuple[str, int]] = frozenset()

    def selected(self, scope):
        return {iid for owner, iid in self.autofix_requests if owner == scope and self.autofix}

    @property
    def reviews(self):
        return self.review != "off"

    @property
    def include_own(self):
        return self.review == "all"

    def checkout(self) -> Path:
        # Resolve lazily so an offline project cannot block unrelated work.
        if not (self.repository / ".git").exists():
            raise ValueError(f"missing checkout at {self.repository}")
        return main_checkout(self.repository)


@dataclass(frozen=True)
class Registry:
    projects: dict[str, LocalProject]


def state_file():
    return paths.state() / "registry.sqlite3"


@contextmanager
def writable():
    file = state_file()
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(file)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS projects (
                          name TEXT PRIMARY KEY, identity TEXT NOT NULL,
                          path TEXT UNIQUE, ref TEXT, owner_path TEXT)""")
            db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.Error as exc:
        raise ValueError(f"{file}: {exc}") from exc


def network_identity(path, forge=None):
    origin = git(path, "remote", "get-url", "origin", check=False).stdout.strip()
    relative = False
    if "://" not in origin:
        remote = re.fullmatch(r"(?:([^@/]+)@)?(\[[^]]+\]|[^:/]+):(.+)", origin)
        if not remote:
            return None
        # Forge accounts address a repository namespace. On a regular SSH
        # account an scp-style path without a leading slash is home-relative.
        relative = not remote[3].startswith("/")
        origin = f"ssh://{remote[2]}/{remote[3]}"
    parsed = urlsplit(origin)
    if parsed.scheme == "file":
        return None
    host = parsed.hostname
    repo = parsed.path.strip("/").removesuffix(".git")
    if not host or not repo:
        raise ValueError("invalid Git origin")
    if host == "github.com":
        repo = repo.lower()
    if ":" in host:
        host = f"[{host}]"
    defaults = {"https": 443, "ssh": 22, "http": 80, "git": 9418}
    if parsed.port is not None and parsed.port != defaults.get(parsed.scheme):
        host += f":{parsed.port}"
    if relative and host not in {"github.com", "gitlab.com", "git.shvacher.ru"}:
        import projects

        if forge is None and projects.binding(path):
            try:
                adapter = projects.declared_project(path)
                forge = adapter.forge if adapter else None
            except (OSError, ValueError):
                # An unavailable adapter must not prevent detaching this clone.
                forge = None
        if forge not in ("github", "gitlab"):
            return f"origin:~{remote[1] or ''}@{host}/{repo}"
    return f"origin:{host}/{repo}"


def history_identity(path, revision):
    args = ("--no-lazy-fetch", "--no-replace-objects")
    root = git(path, *args, "rev-list", "--first-parent", "--max-parents=0",
               revision).stdout.strip()
    # A shallow boundary still has parents in the original commit object.
    try:
        raw = subprocess.check_output(["git", "-C", path, *args, "cat-file", "commit", root])
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(f"cannot read commit {root}") from exc
    headers = raw.partition(b"\n\n")[0]
    return ("shallow:" if b"\nparent " in headers else "root:") + root


def branch_revision(path, ref, *, required=False):
    branch = "refs/heads/" + ref
    if git(path, "rev-parse", "--verify", "--quiet", branch, check=False).returncode:
        if required:
            raise ValueError(f"missing local branch {ref} at {path}")
        return "HEAD"
    return branch


class OwnerMismatch(ValueError):
    """The selected checkout cannot use this project's managed history."""


def matches_history(path, saved, revision):
    if saved.startswith("shallow:"):
        boundary = saved.split(":", 1)[1]
        if git(path, "--no-lazy-fetch", "--no-replace-objects", "cat-file", "-e",
               boundary, check=False).returncode:
            return False
        saved = history_identity(path, boundary)
    return saved == history_identity(path, revision)


def check_owner(db, name, path, revision="HEAD", *, claim=False, binding_default=None,
                forge=None):
    from .sources import project_description

    row = None
    if db is not None:
        row = db.execute(
            "SELECT identity,coalesce(path,owner_path) FROM projects WHERE name=?", (name,)
        ).fetchone()
    if not row and not (claim or binding_default):
        return
    configured = configuration().get(name)
    if not row and not configured and not claim:
        return
    remote = network_identity(path, forge)
    current = remote or history_identity(path, revision)
    if row:
        saved, registered = row
    elif configured:
        primary = configured.checkout()
        saved = network_identity(primary, forge if primary == path else None)
        if not saved:
            branch = configured.ref or binding_default
            if not branch:
                project = project_description(name, primary)
                branch = project.base_branch if project else "main"
            ref = branch_revision(primary, branch, required=True)
            saved = history_identity(primary, ref)
        registered = str(primary)
    else:
        saved, registered = current, None
    if saved != current:
        if saved.startswith("origin:"):
            raise OwnerMismatch(f"{name}: stored history belongs to another repository")
        if remote:
            primary = configured.checkout() if configured else registered and Path(registered)
            if main_checkout(path) != primary:
                raise OwnerMismatch(f"{name}: stored history belongs to another repository")
        if not matches_history(path, saved, revision):
            raise OwnerMismatch(f"{name}: stored history belongs to another repository")
    if claim and (not row or saved != current):
        db.execute("""INSERT INTO projects(name, identity, owner_path) VALUES (?, ?, ?)
                      ON CONFLICT(name) DO UPDATE SET identity=excluded.identity""",
                   (name, current, str(registered or main_checkout(path))))


def verify_owner(name, path, revision="HEAD", *, binding_default=None):
    """Reject an unrelated checkout even when selected directly or through TOML."""
    file = state_file()
    if file.exists():
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
            check_owner(db, name, path, revision, binding_default=binding_default)
    elif binding_default:
        check_owner(None, name, path, revision, binding_default=binding_default)


def binding_ref(name, path, default):
    entry = load().projects.get(name)
    if entry and entry.ref and (not entry.repository.exists() or entry.checkout() == path):
        return entry.ref
    return default


def register(name, path, ref, *, replace=False):
    """Persist local checkouts without granting monitoring or publication rights."""
    with writable() as db:
        store(db, name, path, ref, replace=replace)


@contextmanager
def binding(name, path, ref, *, forge=None):
    """Reserve the path before writing Git settings. Roll back on failure."""
    with writable() as db:
        store(db, name, path, binding_ref(name, path, ref), binding_default=ref,
              forge=forge)
        yield


def store(db, name, path, ref, *, replace=False, binding_default=None, forge=None):
    configured = configuration().get(name)
    if configured:
        same_checkout = configured.checkout() == path
        if replace and (not same_checkout or (configured.ref and configured.ref != ref)):
            raise ValueError(f"{name} is configured in ori-harness/config.toml")
    if configured and same_checkout and configured.ref:
        ref = configured.ref
    if configured and same_checkout and replace:
        binding_default = ref
    check_owner(db, name, path, branch_revision(path, ref), claim=True,
                binding_default=binding_default, forge=forge)
    # Keep the primary path even with an explicit TOML branch. Unbinding
    # after removing the configuration needs it to verify a first origin.
    if configured and not same_checkout:
        return
    owner = db.execute("SELECT name FROM projects WHERE path=?", (str(path),)).fetchone()
    if owner and owner[0] != name:
        raise ValueError(f"{path} is registered as {owner[0]}, run ori project unbind {owner[0]}")
    if not replace:
        previous, branch = db.execute(
            "SELECT path,ref FROM projects WHERE name=?", (name,)
        ).fetchone()
        if previous:
            if not binding_default or Path(previous).exists():
                return
            ref = branch
    db.execute("UPDATE projects SET path=?, ref=? WHERE name=?", (str(path), ref, name))


def unbind(name, repository):
    """Forget a registration and clear only the matching clone's harness settings."""
    import projects

    if name in configuration():
        raise ValueError(f"remove [projects.{name}] from ori-harness/config.toml first")
    with writable() as db:
        row = db.execute("SELECT path,ref FROM projects WHERE name=?", (name,)).fetchone()
        registered = Path(row[0]) if row and row[0] else None
        root = repository.expanduser().resolve() if repository else registered
        if root is None:
            raise ValueError(f"no registration for {name}, specify the checkout path")
        # A deleted clone may now be an ordinary directory inside another repository.
        if (root / ".git").exists():
            root = main_checkout(root)
        matches = registered == root
        bound = (root / ".git").exists() and projects.binding(root) == name
        if not matches and not bound:
            raise ValueError(f"{root}: no binding or registration for {name}")
        if matches and (root / ".git").exists() and network_identity(root):
            # Preserve a first origin while the registered path can still prove it.
            try:
                check_owner(db, name, root, branch_revision(root, row[1]), claim=True)
            except OwnerMismatch:
                pass  # A changed origin must not prevent detaching the clone.
        if bound:
            projects.clear_binding(root)
        if matches:
            db.execute("UPDATE projects SET path=NULL, ref=NULL WHERE name=?", (name,))
    return dict(status="PASS", project=name, repository=str(root),
                unregistered=matches, unbound=bound)


def set_autofix(project, scope, iid, enabled):
    with writable() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS autofix (
                      project TEXT NOT NULL, scope TEXT NOT NULL, iid INTEGER NOT NULL,
                      PRIMARY KEY(project, scope, iid))""")
        if enabled:
            db.execute("INSERT OR IGNORE INTO autofix VALUES (?, ?, ?)", (project, scope, iid))
        else:
            db.execute("DELETE FROM autofix WHERE project=? AND scope=? AND iid=?",
                       (project, scope, iid))


def load() -> Registry:
    projects = configuration()
    file = state_file()
    if file.exists():
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
            for name, path, ref in db.execute(
                "SELECT name,path,ref FROM projects WHERE path IS NOT NULL ORDER BY name"
            ):
                entry = projects.get(name)
                if entry is None:
                    projects[name] = LocalProject(Path(path), ref=ref)
                elif entry.ref is None and (
                    entry.repository.resolve() == Path(path) or not Path(path).exists()
                ):
                    projects[name] = replace(entry, ref=ref)
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='autofix'").fetchone():
                marked = defaultdict(set)
                for name, scope, iid in db.execute("SELECT project,scope,iid FROM autofix"):
                    if name in projects:
                        marked[name].add((scope, iid))
                for name, requests in marked.items():
                    projects[name] = replace(projects[name], autofix_requests=frozenset(requests))
    return Registry(projects)


def settings():
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = home / "ori-harness/config.toml"
    if not path.exists():
        return path, {}
    with path.open("rb") as stream:
        data = tomllib.load(stream)

    if "report_language" in data and data["report_language"] not in ("en", "ru"):
        raise ValueError(f"{path}: expected report_language en or ru")
    return path, data


def configuration():
    path, data = settings()

    def table(value, section, keys):
        if not isinstance(value, dict) or value.keys() - keys:
            raise ValueError(f"{path}: expected [{section}] with {', '.join(sorted(keys))}")
        return value

    table(data, "config", {"projects", "report_language", "dispatcher"})
    entries = data.get("projects", {})
    if not isinstance(entries, dict):
        raise ValueError(f"{path}: expected [projects.NAME] tables")
    projects = {}
    for name, entry in entries.items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError(f"{path}: invalid project name {name!r}")
        table(entry, f"projects.{name}",
              {"repository", "review", "autofix", "review_existing", "ref"})
        value = entry.get("repository")
        if not isinstance(value, str) or not value.startswith(("/", "~/")):
            raise ValueError(f"{path}: projects.{name}.repository must be absolute or use ~/")
        review = entry.get("review", "off")
        if review not in ("off", "others", "all"):
            raise ValueError(f"{path}: projects.{name}.review must be off, others or all")
        for key in ("autofix", "review_existing"):
            if not isinstance(entry.get(key, False), bool):
                raise ValueError(f"{path}: projects.{name}.{key} must be a boolean")
        ref = entry.get("ref")
        if "ref" in entry and (not isinstance(ref, str) or not re.fullmatch(r"[\w./-]+", ref)):
            raise ValueError(f"{path}: invalid projects.{name}.ref")
        projects[name] = LocalProject(
            Path(value).expanduser(), review=review, autofix=entry.get("autofix", False),
            review_existing=entry.get("review_existing", False), ref=ref,
        )
    return projects
