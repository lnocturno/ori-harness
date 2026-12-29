"""Resolve workstation storage without opening stores or creating directories."""

import os
import re
import stat
from pathlib import Path

PROJECT = re.compile(r"[a-z][a-z0-9-]*")


def state():
    home = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(home).absolute() / "ori"


def cache():
    home = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(home).absolute() / "ori" / "cache"


def project(name, *, cached=False):
    if not PROJECT.fullmatch(name):
        raise ValueError(f"invalid project name: {name!r}")
    return (cache() if cached else state()) / "projects" / name


def inventory(name):
    return project(name, cached=True) / "inventory.sqlite3"


def directory(path):
    """Skip missing directories and links, but surface unreadable storage."""
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def projects(name=None, *, cached=False, on_error=None):
    """Skip links. Propagate discovery failures unless the caller handles them."""
    base = cache() if cached else state()
    root = base / "projects"
    if cached and not directory(base.parent):
        return
    if not directory(base) or not directory(root):
        return
    folders = [project(name, cached=cached)] if name is not None else sorted(root.iterdir())
    for folder in folders:
        try:
            present = PROJECT.fullmatch(folder.name) and directory(folder)
        except OSError as error:
            if on_error is None:
                raise
            on_error(folder, error)
            continue
        if present:
            yield folder
