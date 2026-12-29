"""Deliver the editor's Git objects without rebuilding commits or touching the caller's index."""

from pathlib import Path

from ori.common.git import CheckBlocked, git, git_predicate, resolve_revision
from ori.common.task_tree import require
from ori.project import sources as projects


def verify_base(source, base):
    """Accept closure evidence only from a clean checkout of the assigned revision."""
    cwd = Path.cwd()
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    require(Path(common).resolve() == (source / ".git").resolve(),
            "verify the finding in the assigned repository")
    require(resolve_revision(cwd, "HEAD") == base and not git(
        cwd, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"
    ).stdout, f"verify the finding on a clean checkout of {base} before requesting closure")


def branch_name(repo, name):
    require(name and not name.startswith(("-", "refs/")), "expected a local result branch")
    require(
        git(repo, "check-ref-format", "refs/heads/" + name, check=False).returncode == 0,
        "invalid result branch",
    )
    require(
        git(repo, "show-ref", "--verify", "--quiet", "refs/heads/" + name, check=False).returncode
        == 1,
        f"branch already exists: {name}",
    )
    # A worktree can own an unborn branch with no corresponding ref yet.
    fields = git(repo, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
    require(f"branch refs/heads/{name}" not in fields, f"branch checked out: {name}")
    return name


def private_warnings(workspace, plan, head, tip):
    source = workspace / projects.prefix(plan)
    warnings = []
    if head not in (plan["base"], tip):
        warnings.append("Additional commits at private HEAD were not delivered.")
    status = ("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")
    if git(source, *status).stdout:
        warnings.append("Uncommitted changes remain in the private checkout.")
    if git_predicate(source, "show-ref", "--verify", "--quiet", "refs/stash"):
        warnings.append("Stashed changes remain in the private checkout.")
    if git(source, "branch", "--no-merged", tip, "--list").stdout:
        warnings.append("Other private branches contain additional commits.")
    if git(source, "worktree", "list", "--porcelain").stdout.count("worktree ") > 1:
        warnings.append("Additional private worktrees retained.")
    for name in plan["context"]:
        companion = workspace / name
        if (
            resolve_revision(companion, "HEAD") != plan["context"][name]
            or git(companion, *status).stdout
        ):
            warnings.append(f"Changes in read-only context {name} were not delivered.")
    return warnings


def recheck(repo, workspace, plan, result):
    """A pending receipt identifies the delivery, but cannot authorize cleanup later."""
    tip = result.get("head", plan["base"])
    if branch := result.get("branch"):
        try:
            current = git(
                repo, "show-ref", "--hash", "--verify", "refs/heads/" + branch
            ).stdout.strip()
            reachable = current == tip or git_predicate(
                repo, "merge-base", "--is-ancestor", tip, current
            )
        except CheckBlocked:
            reachable = False
        if not reachable:
            result["delivered_branch"] = result.pop("branch")
            result["workspace"] = str(workspace)
            result.setdefault("warnings", []).append(
                f"Cannot confirm that {branch} still contains {tip}. Check the private series."
            )
        elif current != tip:
            result.setdefault("warnings", []).append(f"{branch} advanced from {tip} to {current}.")
    if "workspace" not in result:
        try:
            head = resolve_revision(workspace / projects.prefix(plan), "HEAD")
            warnings = private_warnings(workspace, plan, head, tip)
        except CheckBlocked as error:
            warnings = [f"Cannot verify the private checkout: {error}"]
        if warnings:
            result["workspace"] = str(workspace)
            result.setdefault("warnings", []).extend(warnings)


def prepare(workspace, plan):
    """Pin only the requested private branch before attempting local delivery."""
    source = workspace / projects.prefix(plan)
    ref = "refs/heads/" + plan["branch"]
    pinned = "refs/ori/prepared"
    prior = git_predicate(source, "show-ref", "--verify", "--quiet", pinned)
    if prior:
        # The controller may have stopped before it could save prepared.json.
        tip = resolve_revision(source, pinned)
    elif git_predicate(source, "show-ref", "--verify", "--quiet", ref):
        tip = resolve_revision(source, ref)
    else:
        return None
    base = plan["base"]
    if tip == base:
        return None
    require(
        git_predicate(source, "merge-base", "--is-ancestor", base, tip),
        f"private series does not descend from {base}, retained at {source}",
    )
    # A branch name conflict can outlive subsequent edits in the private checkout.
    if not prior:
        git(source, "update-ref", "--no-deref", pinned, tip, "")
    return tip


def deliver(repo, workspace, plan, branch, tip):
    """Import the pinned commits without resolving the editor's branch again."""
    if not tip:
        return dict(changes=[])
    source = workspace / projects.prefix(plan)
    destination = "refs/heads/" + branch
    current = git(repo, "show-ref", "--hash", "--verify", destination, check=False)
    if current.stdout.strip() != tip:
        branch_name(repo, branch)
        git(
            repo,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            str(source),
            tip,
        )
        git(repo, "update-ref", "--no-deref", destination, tip, "")
    paths = git(repo, "diff", "--name-only", "-z", "--no-renames", plan["base"], tip).stdout
    return dict(branch=branch, head=tip, changes=sorted(filter(None, paths.split("\0"))))
