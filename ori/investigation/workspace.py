"""Keep run files alongside the owning project journal."""

import json
import stat

from ori.common.task_tree import require
from ori.storage import paths


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


def directory(project, kind, run):
    folder = paths.project(project) / "runs" / kind / run
    for part in (folder, *folder.parents[:5]):
        require(not part.is_symlink(), f"refusing linked run directory {part}")
    return folder


def entries(folder, on_error, *, name=None):
    try:
        if not paths.directory(folder):
            return
        if name is None:
            yield from folder.iterdir()
        elif name not in ("", ".", "..") and "/" not in name:
            # A known run only needs search permission on the kind directory.
            yield folder / name
    except OSError as error:
        if on_error is None:
            raise
        on_error(folder, error)


def plans(identity=None, *, kind=None, on_error=None):
    for project in paths.projects(on_error=on_error):
        for folder in entries(project / "runs", on_error):
            if kind is not None and folder.name != kind:
                continue
            for run in entries(folder, on_error, name=identity):
                path = run / "run.json"
                try:
                    if paths.directory(run) and stat.S_ISREG(path.lstat().st_mode):
                        yield path
                except FileNotFoundError:
                    continue
                except OSError as error:
                    if on_error is None:
                        raise
                    on_error(path, error)


def locate(identity):
    matches = list(plans(identity, on_error=lambda path, error: None))
    require(len(matches) == 1, "unknown or ambiguous run")
    return matches[0].parent
