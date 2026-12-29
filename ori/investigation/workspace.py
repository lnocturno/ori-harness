"""Keep run files alongside the owning project journal."""

import json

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


def plans(identity="*", *, on_error=None):
    for project in paths.projects(on_error=on_error):
        root = project / "runs"
        if root.is_symlink() or not root.is_dir():
            continue
        for folder in root.iterdir():
            if not folder.is_symlink() and folder.is_dir():
                for path in folder.glob(f"{identity}/run.json"):
                    if not path.parent.is_symlink() and not path.is_symlink():
                        yield path


def locate(identity):
    matches = list(plans(identity, on_error=lambda path, error: None))
    require(len(matches) == 1, "unknown or ambiguous run")
    return matches[0].parent
