"""Resolve workstation storage without opening stores or creating directories."""

import os
import re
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


def projects(name=None, *, cached=False):
    """Include offline and unbound projects without following directory links."""
    base = cache() if cached else state()
    root = base / "projects"
    if cached and base.parent.is_symlink():
        return
    if base.is_symlink() or root.is_symlink() or not root.is_dir():
        return
    for folder in sorted(root.iterdir()):
        if name is not None and name != folder.name:
            continue
        if PROJECT.fullmatch(folder.name) and not folder.is_symlink() and folder.is_dir():
            yield folder
