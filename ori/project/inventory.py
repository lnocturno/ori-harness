"""Resolve a registered primary checkout or the caller's own worktree."""

import subprocess
from functools import partial
from pathlib import Path

import projects
from ori.common.git import CheckBlocked, CheckError, git, worktrees
from ori.mr.dispatcher import supports_autofix
from ori.mr.forge.origin import origin_url, project_from_origin

from . import registry
from .installation import ROOT

ERRORS = (CheckBlocked, CheckError, OSError, ValueError, subprocess.SubprocessError)


def entries(name=None):
    registered = registry.load().projects
    if not name:
        return registered
    if name not in registered:
        raise CheckError(f"unknown project: {name}")
    return {name: registered[name]}


def current():
    return Path(git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.rstrip("\n")).resolve()


def matching(root, name):
    """Never borrow another clone's monitor policy or registered branch."""
    entry = registry.load().projects.get(name)
    if not entry or not (entry.repository / ".git").exists():
        return None
    return entry if entry.repository.resolve() in worktrees(root) else None


def checkout(entry):
    if not (entry.repository / ".git").exists():
        raise ValueError(f"missing checkout at {entry.repository}")
    paths = worktrees(entry.repository)
    root = paths[0].resolve()
    return root, len(paths)


def resolve(name, entry, *, capability=None):
    root, _ = checkout(entry)
    return root, bound_project(root, name, entry, capability=capability)


def bound_project(root, name, entry, *, capability=None):
    bound = projects.binding(root)
    if bound == name:
        project = projects.select(root, capability=capability)
    elif (bound or entry.reviews or entry.autofix
          or projects.local_setting(root, "harness.projectDir")
          or projects.local_setting(root, "harness.branchPrefix")):
        raise ValueError(f"expected harness.project={name} at {root}")
    elif capability:
        raise ValueError(f"{name} is registered for audit only")
    else:
        project = None
    return project


def policy(name, entry, project):
    if not project and not entry.ref:
        project = projects.description(name)
    return dict(ref=entry.ref or (project.base_branch if project else "main"),
                review=entry.review, autofix=entry.autofix,
                review_existing=entry.review_existing)


def adapter(project):
    if not project:
        return dict(adapter="audit", audit_only=True)
    return dict(adapter="external" if project.directory else "bundled", forge=project.forge,
                base_branch=project.base_branch,
                project_dir=str(project.directory or ROOT / "projects" / project.name),
                supports_review="review" in project.capabilities,
                supports_autofix=supports_autofix(project))


def registered(inspect):
    rows = {}
    for name, entry in sorted(entries().items()):
        row = rows[name] = dict(repository=str(entry.repository))
        try:
            row.update(inspect(name, entry))
        except ERRORS as exc:
            row["error"] = str(exc)
    incomplete = any("error" in row for row in rows.values())
    return dict(status="INCOMPLETE" if incomplete else "PASS", projects=rows)


def describe(name, entry):
    root, project = resolve(name, entry)
    return dict(repository=str(root), **adapter(project), **policy(name, entry, project))


def origin(root):
    # Display only a host and project path. Never expose userinfo or query strings.
    try:
        return "/".join(project_from_origin(origin_url(root)))
    except ERRORS:
        return None


def show(args):
    if args.name:
        entry = entries(args.name)[args.name]
        root, project = resolve(args.name, entry, capability=args.require)
        if not project:
            return dict(status="PASS", project=args.name, repository=str(root),
                        audit_only=True, capabilities=[], registered=True, origin=origin(root),
                        **policy(args.name, entry, None))
    else:
        root = current()
        project = projects.select(root, capability=args.require)
        entry = None if args.require else matching(root, project.name)
    info = projects.info(root, project, args.require)
    if not args.require:
        if not args.json:
            args.display = partial(args.display, selector=args.name)
        info.update(registered=bool(entry), origin=origin(root), **adapter(project))
        info["lint"] = project.lint.names if project.lint else []
        info["skills"] = list(project.prerequisites.skills)
        if "check" in project.capabilities:
            info["checks"] = project.checks.plan(project.name).resolve(None).describe()
            info["osak"] = project.supports_osak
        if "review" in project.capabilities:
            info["review_language"] = project.review_language
        if entry:
            info.update(policy(project.name, entry, project))
    return dict(status="PASS", **info)
