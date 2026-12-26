"""Local evidence of same-tree deliveries, shared by a clone's worktrees."""

import os
import re
import subprocess
from pathlib import Path

from .common import dump, git, read_object
from .snapshot import series_base


def directory(repo):
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.fsdecode(common).rstrip("\n")) / "ori-series"


def record_rewrite(repo, base, original, head, tree):
    """Called only after a series rewrite has moved the branch from original to head."""
    if original != head:
        root = directory(repo)
        root.mkdir(exist_ok=True)
        dump(root / f"{head}.json", dict(base=base, original=original, head=head, tree=tree))


def report_heads(repo, project, head, base):
    """Follow only delivered rewrites on one base. Never search by tree alone."""
    roots = {head: None}
    current = head
    records = directory(repo)
    while (path := records / f"{current}.json").is_file():
        try:
            row = read_object(path)
            original = row["original"]
            if not re.fullmatch(r"[0-9a-f]{40}", original) or original in roots:
                break
            if base is None:
                base = series_base(repo, head, project, None)
            if row["base"] != base or row["head"] != current:
                break
            trees = git(repo, "--no-replace-objects", "rev-parse",
                        f"{original}^{{tree}}", f"{current}^{{tree}}").decode().splitlines()
            if trees != [row["tree"], row["tree"]]:
                break
            for tip in (original, current):
                git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", base, tip)
        except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError):
            # Missing or expired history never invalidates a report for the exact tip.
            break
        roots[original] = base
        current = original
    return roots
