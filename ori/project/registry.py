"""Local project checkouts shared by harness workflows."""

import os
import re
import sqlite3
import tomllib
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class LocalProject:
    repository: Path
    monitor: bool = False
    include_own: bool = False
    review_existing: bool = False
    ref: str | None = None
    maintainer: bool = False

    def checkout(self) -> Path:
        # Resolve lazily so an offline project cannot block unrelated work.
        from ori.common.git import main_checkout

        return main_checkout(self.repository)


@dataclass(frozen=True)
class Registry:
    projects: dict[str, LocalProject]


def state_file():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state.resolve() / "ori-harness/projects.sqlite3"


@contextmanager
def writable():
    file = state_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(file)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS projects (
                          name TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, ref TEXT NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.Error as exc:
        raise ValueError(f"{file}: {exc}") from exc


def register(name, path, ref, *, replace=False):
    """Persist local checkouts without granting monitoring or publication rights."""
    with writable() as db:
        store(db, name, path, ref, replace=replace)


@contextmanager
def binding(name, path, ref):
    """Reserve the path before writing Git settings. Roll back on failure."""
    with writable() as db:
        store(db, name, path, ref, relocate=True)
        yield


def store(db, name, path, ref, *, replace=False, relocate=False):
    configured = configuration().get(name)
    if configured:
        # A monitor entry without a ref still needs the branch from the binding.
        same_checkout = configured.repository.resolve() == path
        if not replace and (not same_checkout or configured.ref):
            return
        if not same_checkout or (configured.ref and configured.ref != ref):
            raise ValueError(f"{name} is configured in ori-harness/config.toml")
    owner = db.execute("SELECT name FROM projects WHERE path=?", (str(path),)).fetchone()
    if owner and owner[0] != name:
        raise ValueError(f"{path} is registered as {owner[0]}, run ori project unbind {owner[0]}")
    if not replace:
        previous = db.execute("SELECT path,ref FROM projects WHERE name=?", (name,)).fetchone()
        if previous:
            if not relocate or Path(previous[0]).exists():
                return
            ref = previous[1]
    db.execute("""INSERT INTO projects VALUES (?,?,?) ON CONFLICT(name)
                  DO UPDATE SET path=excluded.path, ref=excluded.ref""", (name, str(path), ref))


def unbind(name, repository):
    """Forget a registration and clear only the matching clone's harness settings."""
    import projects
    from ori.common.git import main_checkout

    if name in configuration():
        raise ValueError(f"remove [projects.{name}] from ori-harness/config.toml first")
    with writable() as db:
        row = db.execute("SELECT path FROM projects WHERE name=?", (name,)).fetchone()
        registered = Path(row[0]) if row else None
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
        if bound:
            projects.clear_binding(root)
        if matches:
            db.execute("DELETE FROM projects WHERE name=? AND path=?", (name, str(root)))
    return dict(status="PASS", project=name, repository=str(root),
                unregistered=matches, unbound=bound)


def load() -> Registry:
    projects = configuration()
    file = state_file()
    if file.exists():
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
            for name, path, ref in db.execute("SELECT name,path,ref FROM projects ORDER BY name"):
                entry = projects.get(name)
                if entry is None:
                    projects[name] = LocalProject(Path(path), ref=ref)
                elif entry.ref is None and entry.repository.resolve() == Path(path):
                    projects[name] = replace(entry, ref=ref)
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

    table(data, "config", {"projects", "monitor", "report_language", "coordinator"})
    options = table(data.get("monitor", {}), "monitor", {"include_own", "review_existing"})
    if not all(isinstance(value, bool) for value in options.values()):
        raise ValueError(f"{path}: monitor options must be booleans")
    entries = data.get("projects", {})
    if not isinstance(entries, dict):
        raise ValueError(f"{path}: expected [projects.NAME] tables")
    projects = {}
    for name, entry in entries.items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError(f"{path}: invalid project name {name!r}")
        table(entry, f"projects.{name}",
              {"repository", "monitor", "maintainer", "include_own", "review_existing", "ref"})
        value = entry.get("repository")
        if not isinstance(value, str) or not value.startswith(("/", "~/")):
            raise ValueError(f"{path}: projects.{name}.repository must be absolute or use ~/")
        for key in ("monitor", "maintainer"):
            if not isinstance(entry.get(key, False), bool):
                raise ValueError(f"{path}: projects.{name}.{key} must be a boolean")
        policy = {key: entry.get(key, options.get(key, False))
                  for key in ("include_own", "review_existing")}
        if not all(isinstance(value, bool) for value in policy.values()):
            raise ValueError(f"{path}: projects.{name} review options must be booleans")
        ref = entry.get("ref")
        if "ref" in entry and (not isinstance(ref, str) or not re.fullmatch(r"[\w./-]+", ref)):
            raise ValueError(f"{path}: invalid projects.{name}.ref")
        projects[name] = LocalProject(Path(value).expanduser(), entry.get("monitor", False),
                                      ref=ref, maintainer=entry.get("maintainer", False), **policy)
    return projects
