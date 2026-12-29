"""Measure current local state without opening or creating any stores."""

import stat

from ori.check.history import report_root, report_runs
from ori.delegate.jobs import job_root
from ori.journal import database
from ori.mr import chats, state
from ori.mr.dispatcher import store as dispatcher
from ori.project import registry
from ori.storage import paths


def add_commands(group):
    group.add_argument("--json", action="store_true", help="print a machine-readable result")
    group.add_argument("--project", help="limit project storage to one project")
    group.set_defaults(handler=inspect, view="ori.storage.table.display")


def shared_stores():
    reviews = state.state_file()
    yield "Databases", "Projects", registry.state_file()
    yield "Databases", "Reviews", reviews
    yield "Databases", "Dispatcher", dispatcher.path()
    yield "Databases", "MR chats", chats.database()
    yield "Workspaces", "Delegation", job_root()
    yield "Workspaces", "Review tasks", state.task_root(reviews.parent)


def stores(project):
    if project is None:
        yield from shared_stores()
    for folder in paths.projects(project):
        file = database.path(folder.name)
        if not file.is_symlink() and file.is_file():
            yield "Databases", f"Journal ({folder.name})", file
    for folder in paths.projects(project):
        runs = folder / "runs"
        if not runs.is_symlink() and runs.is_dir():
            yield "Workspaces", f"Runs ({folder.name})", runs
    for folder in paths.projects(project, cached=True):
        yield "Cache", f"MR inventory ({folder.name})", paths.inventory(folder.name)


def allocated(path, seen):
    """Count allocated blocks once, including directories but never following links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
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


def inspect(args):
    rows, reports, errors = [], [], []
    seen = set()

    def measure(path):
        try:
            return allocated(path, seen)
        except OSError as error:
            errors.append(str(error))
            return None

    try:
        for group, name, path in stores(args.project):
            files = [path]
            if path.suffix == ".sqlite3":
                files.extend(path.with_name(path.name + s) for s in ("-wal", "-shm", "-journal"))
            sizes = [measure(p) for p in files]
            size = None if None in sizes else sum(sizes)
            rows.append(dict(group=group, name=name, path=str(path), bytes=size))
    except OSError as error:
        errors.append(str(error))
    for osak in (False, True):
        projects = {}
        try:
            for name, run in report_runs(osak, args.project):
                item = projects.setdefault(name, dict(
                    project=name, scope="osak" if osak else "check",
                    path=str(report_root(name, osak)),
                    bytes=0, runs=0, repair_packs=0, latest=run.name[:8],
                ))
                item["runs"] += 1
                item["latest"] = max(item["latest"], run.name[:8])
                packs = run / "repair-packs"
                if not packs.is_symlink() and packs.is_dir():
                    item["repair_packs"] += 1
                size = measure(run)
                if item["bytes"] is not None:
                    item["bytes"] = None if size is None else item["bytes"] + size
        except OSError as error:
            errors.append(str(error))
        reports.extend(projects[name] for name in sorted(projects))
    total = None if errors else sum(item["bytes"] for item in rows + reports)
    return dict(status="INCOMPLETE" if errors else "PASS", project=args.project,
                bytes=total, stores=rows, reports=reports, errors=errors)
