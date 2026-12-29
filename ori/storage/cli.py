"""Measure managed disk space without opening databases or reading reports."""

import stat
from collections import defaultdict

from ori.check.history import report_root, report_runs
from ori.common.git import CheckError
from ori.delegate.jobs import job_root
from ori.journal import database
from ori.mr.dispatcher import store as dispatcher
from ori.project import registry
from ori.storage import paths

STATE = ("journal", "runs", "check", "osak")
CATEGORIES = (*STATE, "cache")


def add_commands(group):
    group.add_argument("--json", action="store_true", help="print a machine-readable result")
    group.add_argument("--project", help="measure only this project, excluding shared storage")
    group.add_argument("--paths", action="store_true", help="show measured files and directories")
    group.set_defaults(handler=inspect, view="ori.storage.table.display")


def stores(folder, cached):
    if cached:
        yield "cache", paths.inventory(folder.name)
        return
    yield "journal", database.path(folder.name)
    for name in ("runs", "review-tasks"):
        yield "runs", folder / name
    yield "check", report_root(folder.name, False)
    yield "osak", report_root(folder.name, True)


def allocated(path, seen, *, expected=None):
    """Count allocated blocks once, including directories but never following links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None if expected else 0
    if expected and not expected(info.st_mode):
        return None
    if stat.S_ISLNK(info.st_mode):
        return 0
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        key = info.st_dev, info.st_ino
        if key in seen:
            return 0
        seen.add(key)
    size = info.st_blocks * 512
    if stat.S_ISDIR(info.st_mode):
        size += sum(allocated(child, seen) for child in path.iterdir())
    return size


def measure(kind, path, seen):
    """Omit absent stores. Only managed run directories belong to a report total."""
    if kind in ("check", "osak"):
        size = None
        for run in report_runs(path):
            size = (size or 0) + allocated(run, seen)
        return size
    expected = stat.S_ISDIR if kind in ("runs", "delegate", "mr-locks", "gui") else stat.S_ISREG
    return allocated(path, seen, expected=expected)


def total(items, kind=None):
    sizes = [item["bytes"] for item in items if kind is None or item["kind"] == kind]
    return None if None in sizes else sum(sizes)


def inspect(args):
    if args.project is not None and not paths.PROJECT.fullmatch(args.project):
        raise CheckError(f"invalid project name: {args.project!r}")
    seen, errors = set(), []
    projects = defaultdict(list)
    shared = []

    def record(items, kind, path):
        suffixes = ("", "-wal", "-shm", "-journal") if path.suffix == ".sqlite3" else ("",)
        for suffix in suffixes:
            target = path.with_name(path.name + suffix)
            try:
                size = measure(kind, target, seen)
                if size is None:
                    continue
            except OSError as error:
                errors.append(str(error))
                size = None
            items.append(dict(kind=kind, path=str(target), bytes=size))

    if args.project is None:
        try:
            if paths.directory(paths.state()):
                record(shared, "registry", registry.state_file())
                record(shared, "dispatcher", dispatcher.path())
                record(shared, "delegate", job_root())
                record(shared, "gui", paths.state() / "gui")
                record(shared, "mr-locks", paths.state() / "mr-locks")
        except OSError as error:
            errors.append(str(error))
            shared.append(dict(kind="shared", path=str(paths.state()), bytes=None))

    incomplete = {}
    for cached, categories in ((False, STATE), (True, ("cache",))):
        visited = set()

        def unreadable(folder, error, cached=cached):
            errors.append(f"{folder}: {error}")
            for kind, path in stores(folder, cached):
                projects[folder.name].append(dict(kind=kind, path=str(path), bytes=None))

        try:
            for folder in paths.projects(args.project, cached=cached, on_error=unreadable):
                visited.add(folder.name)
                for kind, path in stores(folder, cached):
                    record(projects[folder.name], kind, path)
        except OSError as error:
            errors.append(str(error))
            # A project discovered under the other root may own more data here.
            incomplete.update(dict.fromkeys(categories, visited))

    rows = []
    for name, items in projects.items():
        if items:
            row = dict(project=name, bytes=total(items))
            row.update({kind: total(items, kind) for kind in CATEGORIES})
            for kind, visited in incomplete.items():
                if name not in visited:
                    row[kind] = row["bytes"] = None
            if args.paths:
                row["paths"] = items
            rows.append(row)
    rows.sort(key=lambda row: (row["bytes"] is None, -(row["bytes"] or 0), row["project"]))
    result = dict(status="INCOMPLETE" if errors else "PASS", project=args.project,
                  projects=rows, errors=errors, bytes=None)
    if args.project is None:
        result["shared"] = dict(bytes=total(shared))
        if args.paths:
            result["shared"]["paths"] = shared
    if not errors:
        result["bytes"] = total(rows) + total(shared)
    return result
