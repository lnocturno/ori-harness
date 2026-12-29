"""Inspect local Git state without refreshing the index or fetching objects."""

import subprocess

from . import inventory


def snapshot(root):
    # NUL framing keeps paths (including newlines and rename sources) out of headers.
    result = subprocess.run([
        "git", "--no-optional-locks", "--no-lazy-fetch", "-C", root, "status",
        "--porcelain=v2", "--branch", "--ahead-behind", "--untracked-files=all", "-z",
    ], capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "git status failed")
    headers = {}
    changed = untracked = 0
    records = iter(result.stdout.split(b"\0"))
    for record in records:
        if record.startswith(b"# "):
            key, value = record[2:].decode(errors="replace").split(" ", 1)
            headers[key] = value
        elif record.startswith(b"? "):
            untracked += 1
        elif record:
            changed += 1
            if record.startswith(b"2 "):
                next(records)
    ahead = behind = None
    if counts := headers.get("branch.ab"):
        plus, minus = counts.split()
        ahead, behind = int(plus), -int(minus)
    head = headers.get("branch.oid")
    branch = headers.get("branch.head")
    return dict(head=None if head == "(initial)" else head,
                branch=None if branch == "(detached)" else branch,
                upstream=headers.get("branch.upstream"), ahead=ahead, behind=behind,
                changed=changed, untracked=untracked)


def inspect(name, entry):
    root, count = inventory.checkout(entry)
    return dict(repository=str(root), worktrees=count, **snapshot(root))


def status(args):
    return inventory.registered(inspect)
