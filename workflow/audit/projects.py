"""Pin audit inputs from the workstation project registry."""

import os
import re
import sys
import tempfile
from pathlib import Path

import project_registry
from git_ops import git, main_checkout
from task_tree import require

from . import journal

HARNESS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(HARNESS))
from ori_check.snapshot import reject_private_inputs  # noqa: E402

import projects as bundled  # noqa: E402


def repository(repos, name):
    require(name in repos, f"unregistered project: {name}. Run ori-audit register {name} PATH")
    return Path(repos[name]["path"])


def revision(repo, ref):
    return git(
        repo, "--no-lazy-fetch", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"
    ).stdout.strip()


def pin(repos, name, ref=None):
    repo = repository(repos, name)
    branch = repos[name]["ref"]
    # An explicit repeat of the registered branch must never select a same-named tag.
    base = revision(repo, "refs/heads/" + branch if not ref or ref == branch else ref)
    validate_snapshot(name, repo, base)
    return dict(repository=name, ref=ref or branch, base=base, context={})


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


def directory():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state.resolve() / "ori-harness/audit"


def initialize(root, harness):
    """Publish a complete first-use snapshot once, even for simultaneous callers."""
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        stage = Path(tmp) / "audit"
        stage.mkdir(mode=0o700)
        (stage / "runs").mkdir(mode=0o700)
        project_registry.register("ori-harness", harness, "main")
        with journal.connect(stage, write=True) as db:
            require(not db.execute("PRAGMA foreign_key_check").fetchone(), "invalid journal links")
            require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "invalid journal")
        (stage / journal.DB).chmod(0o600)
        try:
            stage.rename(root)
        except OSError:
            if not (root / journal.DB).is_file():
                raise


def registry():
    result = {}
    for name, entry in project_registry.load().projects.items():
        project = bundled.description(name) if not entry.ref else None
        ref = entry.ref or (project.base_branch if project else "main")
        result[name] = dict(path=str(entry.repository), ref=ref)
    return result


def discover(caller, repos, requested=None):
    """Resolve the current checkout without guessing another project's location."""
    if requested in repos:
        return requested
    result = git(caller, "rev-parse", "--show-toplevel", check=False)
    if result.returncode:
        return requested
    main = str(main_checkout(caller))
    for name, entry in repos.items():
        if entry["path"] == main:
            return requested or name
    project = bundled.audit_project(Path(result.stdout.rstrip("\n")))
    if not project or (requested and requested != project.name):
        return requested
    # A submodule can select the project but cannot stand in for its integration branch.
    if project.name in repos or git(
        caller, "rev-parse", "--show-superproject-working-tree"
    ).stdout.strip():
        return project.name
    project_registry.register(project.name, Path(main), project.base_branch)
    repos.update(registry())
    return project.name


def register(name, path, branch):
    require(re.fullmatch(r"[a-z][a-z0-9-]*", name), "invalid project name")
    path = main_checkout(path.expanduser())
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
