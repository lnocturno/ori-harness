"""Resolve a registered primary checkout or the caller's own worktree."""

import subprocess
from dataclasses import dataclass
from pathlib import Path

import projects
from ori.common.git import CheckBlocked, CheckError, git, worktrees
from ori.mr.dispatcher import supports_autofix
from ori.mr.forge.origin import origin_url, project_from_origin

from . import registry
from .installation import ROOT

ERRORS = (CheckBlocked, CheckError, OSError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Target:
    """A dot selects the caller's worktree even when its clone is registered."""

    name: str
    entry: registry.LocalProject | None = None

    def checkout(self):
        if self.entry is None:
            top = git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.rstrip("\n")
            return Path(top).resolve()
        if not (self.entry.repository / ".git").exists():
            raise ValueError(f"missing checkout at {self.entry.repository}")
        return self.entry.checkout()

    def project(self, root, capability=None):
        if self.entry is None:
            return projects.select(root, capability=capability)
        bound = projects.binding(root)
        if bound == self.name:
            return projects.select(root, capability=capability)
        if (bound or self.entry.reviews or self.entry.autofix
                or projects.local_setting(root, "harness.projectDir")
                or projects.local_setting(root, "harness.branchPrefix")):
            raise ValueError(f"expected harness.project={self.name} at {root}")
        if capability:
            raise ValueError(f"{self.name} is registered for audit only")
        return None


def targets(selector):
    if selector == ".":
        return [Target(".")]
    registered = registry.load().projects
    if selector is None:
        return [Target(name, entry) for name, entry in sorted(registered.items())]
    if selector not in registered:
        raise CheckError(f"unknown project: {selector}")
    return [Target(selector, registered[selector])]


def matching(root, name):
    """Never borrow another clone's monitor policy or registered branch."""
    entry = registry.load().projects.get(name)
    if not entry or not (entry.repository / ".git").exists():
        return None
    return entry if entry.repository.resolve() in worktrees(root) else None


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


def origin(root):
    # Display only a host and project path. Never expose userinfo or query strings.
    try:
        return "/".join(project_from_origin(origin_url(root)))
    except ERRORS:
        return None


def profile(target, *, capability=None, extended=False):
    root = target.checkout()
    project = target.project(root, capability)
    if project is None:
        return dict(project=target.name, repository=str(root), capabilities=[], registered=True,
                    origin=origin(root), **adapter(None), **policy(target.name, target.entry, None))
    info = projects.info(root, project, capability)
    if capability and not extended:
        return info
    entry = target.entry or matching(root, project.name)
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
    if extended:
        info.update(required_files=project.required_files,
                    required_submodules=project.required_submodules,
                    executables=project.prerequisites.executables,
                    tools=project.prerequisites.tools)
    return info


def overview(selected, extended):
    rows = {}
    for target in selected:
        try:
            if extended:
                row = profile(target)
            else:
                root = target.checkout()
                project = target.project(root)
                row = dict(repository=str(root), **adapter(project),
                           **policy(target.name, target.entry, project))
        except ERRORS as exc:
            row = dict(repository=str(target.entry.repository), error=str(exc))
        rows[target.name] = row
    incomplete = any("error" in row for row in rows.values())
    return dict(status="INCOMPLETE" if incomplete else "PASS", projects=rows, extended=extended)
