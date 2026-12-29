"""Inspect local Git state without refreshing the index or fetching objects."""

import subprocess

from ori.mr.dispatcher import supports_autofix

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


def status(args):
    rows = {}
    for name, entry in sorted(inventory.entries().items()):
        row = rows[name] = dict(repository=str(entry.repository), monitor=entry.monitor)
        try:
            root, project, count = inventory.resolve(name, entry)
            row.update(repository=str(root), worktrees=count, audit_only=not project,
                       **inventory.policy(name, entry, project))
            if project:
                row.update(forge=project.forge, base_branch=project.base_branch,
                           review="review" in project.capabilities,
                           autofix=supports_autofix(project))
            row.update(snapshot(root))
        except inventory.ERRORS as exc:
            row["error"] = str(exc)
    incomplete = any("error" in row for row in rows.values())
    return dict(status="INCOMPLETE" if incomplete else "PASS", projects=rows)
