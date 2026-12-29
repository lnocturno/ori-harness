"""Pin project inputs from the workstation project registry."""

import re
from pathlib import Path

import projects as bundled
from ori.check.snapshot import reject_private_inputs
from ori.common.git import git, main_checkout
from ori.common.task_tree import require
from ori.project import registry as project_registry
from ori.project.selection import check_binding


def repository(repos, name):
    require(name in repos, f"unregistered project: {name}. Run ori project register {name} PATH")
    return Path(repos[name]["path"])


def revision(repo, ref):
    return git(
        repo, "--no-lazy-fetch", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"
    ).stdout.strip()


def pin(repos, name, ref=None, *, checkout=None):
    repo = repository(repos, name)
    branch = repos[name]["ref"]
    # An explicit repeat of the registered branch must never select a same-named tag.
    ref = branch if ref is None else ref
    base = revision(checkout or repo, "refs/heads/" + branch if ref == branch else ref)
    validate_snapshot(name, repo, base)
    return dict(repository=name, ref=ref, base=base, context={})


def prefix(plan):
    return plan["repository"] + "/" if plan.get("context") else ""


def layout(plan):
    primary = plan["repository"]
    lines = [
        f"Primary repository: {primary} at {plan['base']} in {prefix(plan) or './'}.",
    ]
    for name, sha in plan.get("context", {}).items():
        lines.append(f"Read-only context: {name}/ at {sha}.")
    return lines


def project_description(name, repo):
    """Honor a matching external binding even if the caller checks out a different tree."""
    project = bundled.description(name)
    if project is None and bundled.binding(repo) == name:
        return bundled.declared_project(repo)
    return project


def validate_snapshot(name, repo, revision):
    """Check project markers on the pinned commit, independent of the working tree."""
    project = project_description(name, repo)
    if project is None:
        return
    for path in project.audit_files:
        result = git(repo, "--no-lazy-fetch", "cat-file", "-e", f"{revision}:{path}", check=False)
        require(result.returncode == 0, f"{name}: missing {path} at {revision}")


def require_export(name, repo, revision):
    """Include the clone's policy even when registered under another audit name."""
    project = bundled.description(name)
    if project is None or not project.private_paths:
        project = bundled.declared_project(repo)
        if project is None and (bound := bundled.binding(repo)):
            raise ValueError(f"{repo}: unknown project {bound!r}, bind its project directory")
    if project and project.private_paths:
        reject_private_inputs(repo, (revision, False), project.private_paths)


def registry():
    result = {}
    for name, entry in project_registry.load().projects.items():
        project = bundled.description(name) if not entry.ref else None
        ref = entry.ref or (project.base_branch if project else "main")
        result[name] = dict(path=str(entry.repository), ref=ref)
    return result


def discover(caller, repos, requested=None):
    """Identify a project without modifying the registry."""
    if requested is not None:
        return requested
    if git(caller, "rev-parse", "--show-toplevel", check=False).returncode:
        return None
    main = main_checkout(caller)
    for name, entry in repos.items():
        if Path(entry["path"]).resolve() == main:
            check_binding(main, name)
            return name
    return bundled.binding(main)


def register(name, path, branch=None):
    require(re.fullmatch(r"[a-z][a-z0-9-]*", name), "invalid project name")
    path = main_checkout(path.expanduser())
    check_binding(path, name)
    ref = branch or registry().get(name, {}).get("ref")
    if not ref:
        project = project_description(name, path)
        ref = project.base_branch if project else "main"
    require(
        git(path, "check-ref-format", "refs/heads/" + ref, check=False).returncode == 0,
        "invalid project branch",
    )
    git(path, "--no-lazy-fetch", "rev-parse", "--verify", "refs/heads/" + ref + "^{commit}")
    project_registry.register(name, path, ref, replace=True)
    return dict(status="PASS", project=name, repository=str(path), ref=ref)
