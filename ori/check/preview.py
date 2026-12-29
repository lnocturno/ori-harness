"""Describe local inputs and planned stages without contacting a worker."""

import shlex

from .common import git
from .plan import Executor


def source_branch(root, ref):
    if ref in (None, "HEAD"):
        current = git(root, "branch", "--show-current")
        return current.decode(errors="replace").strip() or None
    return None


def revision(ref, commit):
    if ref and not commit.startswith(ref):
        return f"{ref}  {commit[:8]}"
    return commit[:8]


def source_label(ref, branch, head, *, dirty):
    if ref not in (None, "HEAD"):
        return "Revision  " + revision(ref, head)
    name = f"{branch or 'detached'}  {head[:8]}"
    if ref == "HEAD":
        return f"HEAD  {name}"
    state = "includes local changes" if dirty else "clean"
    return f"Worktree  {name}  ·  {state}"


def check_step(project, step, extended):
    name, kind = step["name"], step["executor"]
    checks = project.checks
    if kind == Executor.LINT:
        action = "Project linters"
        details = dict(lint=project.lint.names if project.lint else ["git diff --check"])
    elif kind == Executor.CHECKPATCH:
        profile, directory = checks.patches[name]
        action = f"Check changes in {profile}"
        details = dict(config=directory)
    elif kind == Executor.COMMAND:
        cmd = checks.commands[name]
        action = cmd.description or shlex.join(cmd.argv)
        details = dict(argv=cmd.argv)
    elif kind == Executor.MODULE:
        action = "Build the KUnit module"
        details = dict(template=checks.kunit.build_template)
    elif kind == Executor.GUEST:
        action = "Run KUnit in QEMU"
        details = dict(template=checks.kunit.guest_template)
    else:
        raise ValueError(f"{name}: unknown check executor {kind}")
    return dict(group=step["component"], action=action, **(details if extended else {}))


def scan_step(inventory, step, extended):
    if step["executor"] == Executor.EXPORT:
        return dict(group="preparation", action="Export compile_commands.json")
    spec = inventory["plan"]["checks"][step["name"]]
    result = dict(group="analysis", action=spec["description"])
    if extended:
        selection = set(spec["targets"].values())
        targets = [name for name in inventory["targets"] if name in selection or "all" in selection]
        result.update(family=spec["family"], targets=targets, max_jobs=step["max_jobs"])
    return result


def describe(project, source, args, meta, *, root, base):
    """Keep the CLI contract separate from the assignment stored in worker reports."""
    inventory = meta.get("osa_k_project")
    rows = []
    for step in meta["plan"]:
        fields = (scan_step(inventory, step, args.extended) if inventory
                  else check_step(project, step, args.extended))
        rows.append(dict(name=step["name"], after=step["after"], **fields))
    result = dict(project=project.name, scope=meta["scope"], plan=rows,
                  ref=args.ref, branch=source_branch(root, args.ref),
                  head=source.head, snapshot=source.commit)
    if inventory:
        if args.extended:
            result.update(osa_k=meta["osa_k"], config=meta["osa_k_config"],
                          targets={name: kind for name, kind in inventory["targets"].items()
                                   if any(name in row.get("targets", []) for row in rows)})
    else:
        changed = git(source.repo, "diff", "--name-only", "-z", "--ignore-submodules=none",
                      base, source.commit, "--")
        result.update(base=base, base_ref=args.base, changed_files=changed.count(b"\0"))
        if args.base is None:
            result["base_branch"] = project.base_branch
    return result
