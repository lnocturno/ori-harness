"""Deliver detached worktrees and integrate local topic branches."""

import fcntl
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import projects
from ori.check.packs import module_names, object_store
from ori.check.rewrites import record_rewrite
from ori.common.git import CheckBlocked, CheckError, git, git_predicate, read_text
from ori.snapshot.history import require_patch_history
from ori.snapshot.worktree import check_snapshot, resolve_commit


def git_operation(repository: Path) -> bool:
    git_dir = Path(git(repository, "rev-parse", "--absolute-git-dir").stdout.rstrip("\n"))
    markers = (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "BISECT_START",
        "sequencer",
        "rebase-merge",
        "rebase-apply",
    )
    return any((git_dir / marker).exists() for marker in markers)


def require_no_ignored(task: Path) -> None:
    ignored = git(task, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if ignored.stdout:
        first = ignored.stdout.split("\0", 1)[0]
        raise CheckError(f"ignored file {first} in task worktree; keeping {task}")


def retain_gitlink(common: Path, name: str, parent: Path, path: str, revision: str) -> Path:
    if not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise CheckError(f"invalid submodule name: {name}")
    child = parent / path
    store = common / "modules" / name
    if not store.exists():
        fmt = git(child, "rev-parse", "--show-object-format").stdout.strip()
        # A parent unpacked from a repair report has no origin of its own.
        # Let Git resolve relative URLs against the durable parent's remote.
        remote = git(common, "--git-dir=.", "--work-tree=.", "config", "--get",
                     "remote.origin.url", check=False)
        options = (
            ("-c", f"remote.origin.url={remote.stdout.strip()}") if not remote.returncode else ()
        )
        git(parent, *options, "submodule", "init", "--", path)
        url = git(parent, "config", "--get", f"submodule.{name}.url").stdout.strip()
        store.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=store.parent) as tmp:
            fresh = Path(tmp) / "repo"
            git(child, "init", "--bare", "--template=", f"--object-format={fmt}", str(fresh))
            git(fresh, "--git-dir=.", "remote", "add", "origin", url)
            git(fresh, "--git-dir=.", "config", "core.bare", "false")
            try:
                fresh.rename(store)
            except OSError:
                if not (store / "HEAD").is_file():
                    raise
    # A deinitialized module can still point core.worktree at an absent directory.
    options = ("--git-dir=.", "--work-tree=.")
    ref = f"refs/ori-harness/gitlinks/{revision}"
    if git(store, *options, "cat-file", "-e", revision + "^{commit}", check=False).returncode:
        git(store, *options, "fetch", "--no-tags", "--no-write-fetch-head",
            "--no-recurse-submodules", "--update-shallow", str(child), f"{revision}:{ref}")
    else:
        git(store, *options, "update-ref", ref, revision)
    return store


def worktree_remove_options(task: Path) -> list[str]:
    """Git requires --force for worktrees with submodules, even when clean."""
    require_no_ignored(task)
    stores = set()
    populated = False

    def inspect(parent: Path, common: Path) -> None:
        nonlocal populated
        names = {}
        for entry in git(parent, "ls-files", "--stage", "-z").stdout.split("\0"):
            if not entry.startswith("160000 "):
                continue
            metadata, path = entry.split("\t", 1)
            revision = metadata.split()[1]
            child = parent / path
            if not (child / ".git").exists():
                if child.is_symlink() or (
                    child.exists() and (not child.is_dir() or any(child.iterdir()))
                ):
                    raise CheckError(f"uninitialized submodule contains local files: {child}")
                continue
            populated = True
            status = git(child, "status", "--porcelain", "--untracked-files=all",
                         "--ignored=matching", "--ignore-submodules=none")
            if (status.stdout or git_operation(child)
                    or git(child, "rev-parse", "HEAD").stdout.strip() != revision):
                raise CheckError(f"submodule has local changes or a pending operation: {child}")
            # A private submodule object store is removed along with the worktree.
            # Keep commits reachable only from its local branches, stash or reflogs.
            if git(child, "rev-list", "-1", "--all", "--reflog", "--not", "HEAD",
                   "--remotes").stdout:
                raise CheckError(f"submodule has local history to preserve: {child}")
            listed = git(child, "worktree", "list", "--porcelain", "-z").stdout
            if len(listed.rstrip("\0").split("\0\0")) > 1:
                raise CheckError(f"submodule has additional worktrees: {child}")
            stores.add(Path(git(child, "rev-parse", "--absolute-git-dir").stdout.strip()))
            if not names:
                names = module_names(object_store(parent), "HEAD")
            if path not in names:
                raise CheckError(f"missing .gitmodules entry for {child}")
            inspect(child, retain_gitlink(common, names[path], parent, path, revision))

    common = git(task, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    try:
        inspect(task, Path(common))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(f"cannot preserve submodules in {task}: {exc}") from exc
    modules = Path(git(task, "rev-parse", "--absolute-git-dir").stdout.strip()) / "modules"
    if modules.exists():
        for head in modules.rglob("HEAD"):
            if (head.parent / "objects").is_dir() and head.parent not in stores:
                raise CheckError(f"uninspected submodule store: {head.parent}")
    return ["--force"] if populated or modules.exists() else []


def check_candidate(task, base, head):
    """Check the final replayed or squashed commit before moving either ref."""
    command = ["ori", "check", "--reuse", "--base", base, "--ref", head]
    if subprocess.run(command, cwd=task, stdout=sys.stderr).returncode:
        raise CheckError(f"ori check failed for {base}..{head}; keeping {task}")


@contextmanager
def worktree_guard(repository: Path, mode: int):
    """Keep detached checkouts available while other deliveries inspect Git state."""
    common = git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with (Path(common.stdout.rstrip("\n")) / "ori-worktrees.lock").open("a") as lock:
        fcntl.flock(lock, mode)
        yield


def target_checkout(repository: Path, task: Path | None, branch: str) -> Path | None:
    """Locate a branch checkout and validate a detached delivery task when supplied."""
    with worktree_guard(repository, fcntl.LOCK_SH):
        return inspect_checkouts(repository, task, branch)


def inspect_checkouts(repository: Path, task: Path | None, branch: str) -> Path | None:
    ref = f"refs/heads/{branch}"
    if branch.startswith("-") or not git_predicate(repository, "check-ref-format", ref):
        raise CheckError(f"invalid local branch name: {branch}")
    entries = git(repository, "worktree", "list", "--porcelain", "-z").stdout.split("\0\0")
    checkouts = []
    detached_task = False
    for index, entry in enumerate(entries):
        fields = entry.split("\0")
        if not fields[0].startswith("worktree "):
            continue
        path = Path(fields[0][len("worktree ") :]).resolve()
        if path == task:
            if any(field.split(" ", 1)[0] == "locked" for field in fields):
                raise CheckError(f"task worktree is locked: {task}")
            detached_task = index > 0 and "detached" in fields and path != repository
        if f"branch {ref}" in fields:
            checkouts.append(path)
        # Git detaches HEAD while rebasing or bisecting a checked-out branch.
        elif "detached" in fields and path.is_dir():
            git_dir = Path(git(path, "rev-parse", "--absolute-git-dir").stdout.rstrip("\n"))
            for marker in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
                name = git_dir / marker
                if name.is_file() and read_text(name).rstrip("\n") in (ref, branch):
                    raise CheckError(f"{branch} has a pending Git operation in {path}")
    if task is not None and (not detached_task or git_operation(task)):
        raise CheckError(
            "delivery requires a separate detached task worktree without a Git operation"
        )
    if len(checkouts) > 1:
        raise CheckError(f"{branch} has multiple checkouts")
    if not checkouts:
        return None
    target = checkouts[0]
    active = git(target, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
    if active != ref or git_operation(target):
        raise CheckError(f"{branch} checkout changed or has a pending Git operation")
    return target


def verified_candidate(task, base, head, *, original=None):
    snapshot = check_snapshot(task, base, head, require_no_untracked=True, same_tree_as=original)
    if snapshot["errors"]:
        raise CheckError(", ".join(snapshot["errors"]))
    return snapshot


def remove_delivered(repository, task, branch, head, cleanup_options):
    ref = f"refs/heads/{branch}"
    try:
        with worktree_guard(repository, fcntl.LOCK_EX):
            if git(repository, "show-ref", "--verify", "--hash", ref).stdout.strip() != head:
                raise CheckError(f"{branch} moved during delivery; keeping {task}")
            git(repository, "worktree", "remove", *cleanup_options, str(task))
    except (CheckBlocked, OSError) as exc:
        raise CheckBlocked(
            f"{branch} delivered at {head}; cleanup of {task} failed: {exc}"
        ) from exc


def require_free_target(repository: Path, task: Path | None, branch: str) -> None:
    target = target_checkout(repository, task, branch)
    if target is not None:
        raise CheckError(f"{branch} is checked out at {target}. Free the branch before delivery.")


def deliver(
    repository: Path, worktree: Path, branch: str, base: str, head: str, previous: str | None
) -> dict:
    task = worktree.resolve()
    require_free_target(repository, task, branch)
    if previous is not None:
        previous = resolve_commit(repository, previous)
        base = resolve_commit(repository, base)
        if not git_predicate(repository, "merge-base", "--is-ancestor", base, previous):
            raise CheckError("base must be the previous branch tip or its ancestor")
    projects.select(task, capability="dev")
    require_patch_history(task, base, head)
    require_no_ignored(task)
    verified_candidate(task, base, head)
    cleanup_options = worktree_remove_options(task)
    if previous is not None:
        if not git_predicate(repository, "merge-base", "--is-ancestor", previous, head):
            raise CheckError("delivery would rewrite the existing branch")
    require_free_target(repository, task, branch)
    if previous is None:
        git(repository, "branch", "--", branch, head)
    else:
        git(repository, "update-ref", "--no-deref", f"refs/heads/{branch}", head, previous)
    remove_delivered(repository, task, branch, head, cleanup_options)
    return {"status": "PASS", "branch": branch, "base": base, "head": head}


def deliver_rewrite(repository: Path, worktree: Path, branch: str, base: str, head: str,
                    original: str) -> dict:
    task = worktree.resolve()
    target_checkout(repository, task, branch)
    snapshot = verified_candidate(task, base, head, original=original)
    if not git_predicate(repository, "merge-base", "--is-ancestor", base, original):
        raise CheckError("series base is not an ancestor of the original tip")
    for tip in {original, head}:
        require_patch_history(task, base, tip)
    projects.select(task, capability="series")
    cleanup_options = worktree_remove_options(task)
    ref = f"refs/heads/{branch}"
    # Identical trees let a checked-out target keep its index and worktree intact.
    git(repository, "update-ref", "--no-deref", "--create-reflog", "-m", "prepare patch series",
        ref, head, original)
    try:
        record_rewrite(repository, base, original, head, snapshot["head_tree"])
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Series delivered but report reuse is unavailable: {exc}", file=sys.stderr)
    remove_delivered(repository, task, branch, head, cleanup_options)
    return dict(status="PASS", branch=branch, base=base, original=original, head=head,
                tree=snapshot["head_tree"],
                before=int(git(repository, "rev-list", "--count", f"{base}..{original}").stdout),
                after=int(git(repository, "rev-list", "--count", f"{base}..{head}").stdout),
                subjects=git(repository, "log", "--reverse", "--format=%s",
                             f"{base}..{head}").stdout.splitlines())


def check_merge_branches(repository, task, target, base, branch, head):
    """Only integrate into the caller's clean checkout, from a free local branch."""
    if target_checkout(repository, task, target) != repository:
        raise CheckError(f"run merge from the {target} checkout")
    require_free_target(repository, task, branch)
    for name, expected in ((target, base), (branch, head)):
        ref = f"refs/heads/{name}"
        if git_predicate(repository, "symbolic-ref", "--quiet", ref):
            raise CheckError(f"expected a direct branch ref: {ref}")
        if git(repository, "show-ref", "--verify", "--hash", ref).stdout.strip() != expected:
            raise CheckError(f"{name} moved from {expected}")
    result = check_snapshot(repository, base, base, allow_empty=True,
                            require_full_checkout=True, require_no_untracked=True)
    if result["errors"]:
        raise CheckError(f"{target}: " + ", ".join(result["errors"]))


def linear_count(task, base, head):
    commits = f"{base}..{head}"
    if git(task, "rev-list", "--merges", "-1", commits).stdout:
        raise CheckError("the series contains a merge commit")
    return int(git(task, "rev-list", "--count", commits).stdout)


def replay_series(task, base, head, squash):
    forks = git(task, "merge-base", "--all", base, head).stdout.splitlines()
    if len(forks) != 1:
        raise CheckError("the series needs a unique merge base")
    fork = forks[0]
    if fork == head:
        raise CheckError("the source is already in the target, no branch deleted")
    verified_candidate(task, fork, head)
    require_no_ignored(task)
    count = linear_count(task, fork, head)
    if fork != base:
        require_patch_history(task, fork, head)
        # A detached rebase must not move any local branches or drop equivalent patches.
        git(task, "rebase", "--merge", "--no-update-refs", "--no-rebase-merges",
            "--no-autosquash", "--no-autostash", "--no-fork-point", "--reapply-cherry-picks",
            "--empty=keep", "--keep-empty", "--onto", base, fork)
        replayed = git(task, "rev-parse", "HEAD").stdout.strip()
        if linear_count(task, base, replayed) != count:
            raise CheckError("rebase changed the number of commits")
        verified_candidate(task, base, replayed)
    else:
        replayed = head
    if squash is None:
        return replayed, count

    # Give the replayed tree a single parent without resetting the index or a branch.
    require_patch_history(task, base, replayed)
    tree = git(task, "rev-parse", replayed + "^{tree}").stdout.strip()
    message = read_text(squash)
    if not message.strip():
        raise CheckError("empty squash message")
    candidate = git(task, "commit-tree", tree, "-p", base, stdin=message).stdout.strip()
    git(task, "update-ref", "--no-deref", "HEAD", candidate, replayed)
    verified_candidate(task, base, candidate, original=replayed)
    return candidate, count


def submodule_updates(repository, base, candidate):
    """Verify changed gitlinks in populated submodules before moving the branch."""
    changes = git(repository, "diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames",
                  "--ignore-submodules=none", "-z", base, candidate).stdout.rstrip("\0").split("\0")
    for record, path in zip(changes[::2], changes[1::2]):
        child = repository / path
        if not record.startswith(":160000 160000 ") or not (child / ".git").exists():
            continue
        revision = record.split()[3]
        if git_predicate(child, "symbolic-ref", "-q", "HEAD"):
            raise CheckError(f"detach the submodule branch before updating {path}")
        git(child, "--no-lazy-fetch", "cat-file", "-e", revision + "^{commit}")
        yield child, revision


def merge_series(repository, worktree, branch, base, head, squash):
    project = projects.select(repository, capability="merge")
    target = project.base_branch
    if branch == target:
        raise CheckError(f"cannot merge {target} into itself")
    task = worktree.resolve()
    check_merge_branches(repository, task, target, base, branch, head)
    candidate, count = replay_series(task, base, head, squash)
    require_patch_history(task, base, candidate)
    require_no_ignored(task)
    check_candidate(task, base, candidate)
    verified_candidate(task, base, candidate)
    cleanup = worktree_remove_options(task)

    # Other chats can prepare candidates concurrently. Serialize only the final update.
    directory = Path(git(repository, "rev-parse", "--absolute-git-dir").stdout.strip())
    with (directory / "ori-merge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        check_merge_branches(repository, task, target, base, branch, head)
        updates = list(submodule_updates(repository, base, candidate))
        git(repository, "-c", "submodule.recurse=false", "merge", "--no-squash",
            "--no-autostash", "--no-overwrite-ignore", "--ff-only", candidate)
        try:
            for child, revision in updates:
                git(child, "checkout", "--detach", "--no-recurse-submodules",
                    "--no-overwrite-ignore", revision)
            check_merge_branches(repository, task, target, candidate, branch, head)
            # The original may no longer be reachable after rebase or squash.
            # Check both refs in the same transaction that deletes the source.
            git(repository, "update-ref", "--no-deref", "--stdin", stdin=(
                f"verify refs/heads/{target} {candidate}\n"
                f"delete refs/heads/{branch} {head}\n"
            ))
        except (CheckBlocked, CheckError) as exc:
            raise CheckBlocked(
                f"fast-forward to {candidate} completed, check {target} and {branch} "
                f"before cleanup: {exc}"
            ) from exc
        remove_delivered(repository, task, target, candidate, cleanup)
    return dict(status="PASS", branch=branch, target=target, base=base, original=head,
                head=candidate, before=count, after=1 if squash else count, deleted=True)
