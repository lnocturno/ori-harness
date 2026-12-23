#!/usr/bin/env python3
"""Git delivery and validation commands for the ORI patch workflow."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from git_ops import CheckBlocked, CheckError, git, git_predicate, read_text

# The installed command is a link into the harness. Read registry definitions
# from the pinned project tree with the same planner as the remote runner.
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from ori_check.cli import checks  # noqa: E402
from ori_check.common import git as git_bytes  # noqa: E402
from ori_check.common import read_object  # noqa: E402
from ori_check.history import lookup, report_directory, same_run_settings  # noqa: E402
from ori_check.packs import gitlink_store, module_names, object_store, unpack  # noqa: E402
from ori_check.rewrites import record_rewrite  # noqa: E402
from ori_check.snapshot import SNAPSHOT_SUBJECT, check_index_flags, has_untracked  # noqa: E402

import projects  # noqa: E402


class CheckArgumentParser(argparse.ArgumentParser):
    """Argument parser that keeps failures in the machine-readable result path."""

    def error(self, message: str) -> None:
        raise CheckError(message)


def resolve_commit(repository: Path, value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise CheckError(f"commit must be a literal full SHA: {value}")
    result = git(repository, "cat-file", "-t", value)
    if result.stdout.strip() != "commit":
        raise CheckError(f"object is not a commit: {value}")
    return value


def check_snapshot(
    repository: Path,
    base: str,
    head: str,
    *,
    allow_empty: bool = False,
    require_no_untracked: bool = False,
    require_full_checkout: bool = False,
    same_tree_as: str | None = None,
) -> dict[str, Any]:
    resolved_base = resolve_commit(repository, base)
    resolved_head = resolve_commit(repository, head)
    errors: list[str] = []

    if resolved_base == resolved_head and not allow_empty:
        errors.append("empty commit range")

    if not git_predicate(
        repository,
        "merge-base",
        "--is-ancestor",
        resolved_base,
        resolved_head,
    ):
        errors.append("base is not an ancestor of head")

    current = git(repository, "rev-parse", "HEAD").stdout.strip()
    if current != resolved_head:
        errors.append(f"stale snapshot: HEAD={current}, expected={resolved_head}")

    for cached, message in (
        (False, "unstaged tracked changes are present"),
        (True, "staged tracked changes are present"),
    ):
        args = ["diff"]
        if cached:
            args.append("--cached")
        args.extend(["--quiet", "--ignore-submodules=untracked"])
        if not git_predicate(repository, *args):
            errors.append(message)

    try:
        roots = check_index_flags(repository, require_full=require_full_checkout)
        if require_no_untracked and has_untracked(roots):
            errors.append("untracked files are present")
    except ValueError as exc:
        errors.append(str(exc))
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(f"cannot inspect the index in {repository}: {exc}") from exc

    tree_evidence: dict[str, str] = {}
    if same_tree_as is not None:
        reference = resolve_commit(repository, same_tree_as)
        head_tree = git(repository, "rev-parse", f"{resolved_head}^{{tree}}").stdout.strip()
        reference_tree = git(repository, "rev-parse", f"{reference}^{{tree}}").stdout.strip()
        tree_evidence = {
            "same_tree_as": reference,
            "head_tree": head_tree,
            "reference_tree": reference_tree,
        }
        if head_tree != reference_tree:
            errors.append("head tree differs from the preserved snapshot")

    return {
        "base": resolved_base,
        "errors": errors,
        "head": resolved_head,
        "status": "PASS" if not errors else "FAIL",
        **tree_evidence,
    }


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
    command = ["ori-check", "--reuse", "--base", base, "--ref", head]
    if subprocess.run(command, cwd=task, stdout=sys.stderr).returncode:
        raise CheckError(f"ori-check failed for {base}..{head}; keeping {task}")


@contextmanager
def worktree_guard(repository: Path, mode: int):
    """Keep detached checkouts available while other deliveries inspect Git state."""
    common = git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with (Path(common.stdout.rstrip("\n")) / "ori-worktrees.lock").open("a") as lock:
        fcntl.flock(lock, mode)
        yield


def target_checkout(repository: Path, task: Path, branch: str) -> Path | None:
    """Require a detached task and locate any worktree using the result branch."""
    with worktree_guard(repository, fcntl.LOCK_SH):
        return inspect_checkouts(repository, task, branch)


def inspect_checkouts(repository: Path, task: Path, branch: str) -> Path | None:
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
    if not detached_task or git_operation(task):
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


def changed_gitlinks(repo, base, head):
    """Yield each new submodule revision with its declaring configuration."""
    verified = set()
    series = git(repo, "rev-list", "--reverse", "--topo-order", f"{base}..{head}")
    for commit in series.stdout.splitlines():
        raw = git(repo, "diff-tree", "--root", "-m", "-r", "--raw", "--no-abbrev", "-z",
                  "--no-commit-id", "--no-renames", "--ignore-submodules=none", commit)
        fields = raw.stdout.rstrip("\0").split("\0")
        changes = {path: meta.split()[1] for meta, path in zip(fields[::2], fields[1::2])}
        if ".gitmodules" not in changes and "160000" not in changes.values():
            continue
        links = {}
        config = None
        for entry in git(repo, "ls-tree", "-rz", commit).stdout.split("\0")[:-1]:
            meta, path = entry.split("\t", 1)
            oid = meta.split()[2]
            if path == ".gitmodules":
                config = oid
            elif meta.startswith("160000 ") and (path in changes or ".gitmodules" in changes):
                links[path] = oid
        pending = [(path, oid) for path, oid in links.items()
                   if (config, path, oid) not in verified]
        if pending:
            if config is None:
                raise CheckError(f"{commit} has a gitlink for {pending[0][0]} but no .gitmodules")
            yield commit, pending
            verified.update((config, path, oid) for path, oid in pending)


def reject_snapshots(repository, *revisions, module=None):
    options = ("--git-dir=.", "--work-tree=.") if module else ()
    matches = git(repository, *options, "log", "--no-show-signature", "--format=%H %s",
                  "--fixed-strings", "--grep=" + SNAPSHOT_SUBJECT, *revisions, "--")
    for line in matches.stdout.splitlines():
        commit, _, subject = line.partition(" ")
        if subject == SNAPSHOT_SUBJECT:
            where = module or "patch history"
            raise CheckError(f"temporary validation snapshot {commit} in {where}; "
                             "apply only the intended changes on the original clean base")


def require_source_history(repository, base, head):
    # Include the base itself in case a repair started at the temporary commit.
    reject_snapshots(repository, head, "--not", base + "^@")


def require_module_history(repository, commit, links):
    try:
        store = object_store(repository)
        names = module_names(store, commit)
        for path, revision in links:
            if path not in names:
                raise CheckError(f"{commit}: missing .gitmodules entry for {path}")
            child = gitlink_store(store, path, names[path], revision)
            reject_snapshots(child, revision, module=path)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(f"{commit}: cannot verify submodule history: {exc}") from exc


def require_patch_history(repository, base, head):
    require_source_history(repository, base, head)
    for commit, links in changed_gitlinks(repository, base, head):
        require_module_history(repository, commit, links)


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


def require_free_target(repository: Path, task: Path, branch: str) -> None:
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
    bound_project(task, "dev")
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
    bound_project(task, "series")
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
    project = bound_project(repository, "merge")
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


def repair_worktree(repository: Path, folder: Path, task: Path) -> dict:
    """Restore a dirty failed run without reading the caller's current files."""
    if task.exists() or task.is_symlink():
        raise CheckError(f"repair worktree path already exists: {task}")
    try:
        manifest = json.loads((folder / "input.json").read_bytes())
        base = resolve_commit(repository, manifest["head"])
        head, tree = manifest["snapshot"], manifest["tree"]
        with tempfile.TemporaryDirectory(prefix="ori-check-restore-") as tmp:
            src = Path(tmp) / "src"
            unpack(Path(tmp), saved_packs=folder / "repair-packs")
            if git(src, "rev-parse", "HEAD", "HEAD^", "HEAD^{tree}").stdout.splitlines() != [
                head, base, tree
            ]:
                raise CheckError("saved source differs from the reported snapshot, base or tree")
            modules = git(src, "submodule", "status", "--recursive").stdout.splitlines()
            if any(not line.startswith(" ") for line in modules):
                raise CheckError("saved submodule differs from the checked gitlink")
            git(repository, "fetch", "--no-tags", "--no-write-fetch-head",
                "--no-recurse-submodules", str(src), head)
            git(repository, "worktree", "add", "--detach", "--", str(task), head)
            sparse = git(task, "config", "--bool", "--get", "core.sparseCheckout", check=False)
            if sparse.stdout.strip() == "true":
                git(task, "sparse-checkout", "disable")
            # Each captured submodule has its own complete object store, including nested WIP.
            for entry in git_bytes(src, "ls-tree", "-rz", "HEAD").split(b"\0"):
                if entry.startswith(b"160000 "):
                    path = os.fsdecode(entry.split(b"\t", 1)[1])
                    dest = task / path
                    if dest.is_dir():
                        dest.rmdir()
                    shutil.move(str(src / path), dest)
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        raise CheckError(f"cannot restore repair worktree at {task}: {exc}") from exc
    return dict(status="PASS", worktree=str(task), base=base, head=head, tree=tree)


def check_report(
    repository: Path,
    folder: Path | None,
    head: str,
    branch: str | None,
    required: str = "check",
    profile: str | None = None,
    targets: list[str] | None = None,
    *, for_publication: bool = False, base: str | None = None, only=None,
) -> dict:
    head = resolve_commit(repository, head)
    if (
        branch
        and git(repository, "show-ref", "--verify", "--hash", f"refs/heads/{branch}").stdout.strip()
        != head
    ):
        raise CheckError("local branch moved from the expected checked commit")
    project = bound_project(repository, "check", revision=head)
    requested_hosts = set(targets or ())

    def matches(_, manifest):
        return ((not requested_hosts or
                 {h["target"] for h in manifest["configured_hosts"]} == requested_hosts)
                and (required == "osak" or base is None or manifest.get("base") == base))

    try:
        if required == "osak":
            if for_publication:
                raise CheckError("OSA-K reports cannot authorize publication")
            project = project.for_osak()
        elif only:
            raise CheckError("--only requires --require osak")
        filters = dict(project=project, profile=profile, base=base, only=only, compatible=matches)
        history = report_directory(project, head)
        if for_publication and (folder is None or not base):
            raise CheckError("publication requires an ori-check report and series base")
        if folder is not None:
            pinned = read_object(folder / "input.json")
            if required == "check" and base and pinned.get("base") != base:
                raise CheckError("checked series base differs from publication base")
            host_filter = filters["compatible"]
            filters["compatible"] = lambda path, manifest: (
                (not host_filter or host_filter(path, manifest))
                and same_run_settings(pinned, manifest)
            )
            result = lookup(repository, history, head, required, additional_parent=folder.parent,
                            **filters)
            # Verify a different explicitly supplied report too. In the common
            # case the latest receipt already covered every pinned artifact.
            if (result and result["status"] == "PASS"
                    and result["report"] != str(folder.resolve())):
                result = lookup(repository, history, head, required, folder=folder, **filters)
        else:
            result = lookup(repository, history, head, required, folder=folder, **filters)
    except OSError as err:
        raise CheckBlocked(f"cannot read validation report: {err}") from err
    except (ValueError, TypeError, KeyError, SyntaxError, subprocess.CalledProcessError) as err:
        raise CheckError(f"cannot verify validation report: {err}") from err
    if result is None:
        raise CheckError(f"no matching {required} report for {head}")
    return result


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = CheckArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    project = subparsers.add_parser("project", help="describe the bound project in this worktree")
    project.add_argument("--repository", type=Path, default=Path.cwd())
    project.add_argument("--require", help="require a supported project capability")

    bind = subparsers.add_parser("bind", help="configure a clone without installing user files")
    bind.add_argument("project", type=projects.project_argument,
                      help="bundled name or path to a project directory")
    bind.add_argument("repository", type=Path, nargs="?", default=Path.cwd())
    projects.add_binding_options(bind)

    unbind = subparsers.add_parser("unbind", help="remove a clone binding and local registration")
    unbind.add_argument("project", help="registered project name")
    unbind.add_argument("repository", type=Path, nargs="?", help="default: registered checkout")

    setup = subparsers.add_parser("check-setup", help="check the installation and bound project")
    setup.add_argument("--repository", type=Path)
    setup.add_argument("--all", action="store_true", help="inspect registered checkouts locally")
    setup.add_argument("--bin-dir", type=Path, help="override the installed command directory")

    snapshot = subparsers.add_parser("snapshot")
    snapshot.add_argument("--repository", required=True, type=Path)
    snapshot.add_argument("--base", required=True)
    snapshot.add_argument("--head", required=True)
    snapshot.add_argument("--allow-empty", action="store_true")
    snapshot.add_argument("--require-no-untracked", action="store_true")
    snapshot.add_argument("--require-full-checkout", action="store_true")
    snapshot.add_argument("--same-tree-as", help="require the tree of this literal full commit SHA")

    delivery = subparsers.add_parser("deliver", help="deliver a detached patch worktree")
    series = subparsers.add_parser("deliver-rewrite", help="deliver a same-tree series rewrite")
    merge = subparsers.add_parser("merge", help="integrate a local series and delete its branch")
    for command in (delivery, series, merge):
        command.add_argument("--repository", type=Path, default=Path.cwd())
        command.add_argument("--worktree", type=Path, required=True)
        command.add_argument("--branch", required=True)
        command.add_argument("--base", required=True)
        command.add_argument("--head", required=True)
    delivery.add_argument("--previous", help="expected tip of an existing local branch")
    series.add_argument("--original", required=True, help="original tip and tree to preserve")
    merge.add_argument("--squash", type=Path, metavar="MESSAGE_FILE",
                       help="make one commit with the message in this file")

    report = subparsers.add_parser("report", help="verify or locate a passing validation report")
    report.add_argument("folder", nargs="?", type=Path, help="default: latest matching run")
    report.add_argument("--require", default="check", choices=["check", "osak"])
    report.add_argument("--only", type=checks, help="verify this exact OSA-K analyzer selection")
    report.add_argument("--profile", help="require a report from this host profile")
    report.add_argument("--base", help="expected series base SHA")
    report.add_argument("--target", action="append", help="require the specified set of hosts")
    report.add_argument("--repository", type=Path, default=Path.cwd())
    report.add_argument("--head", required=True, help="expected full commit SHA")
    report.add_argument("--branch", help="also verify this local branch still points at the commit")

    repair = subparsers.add_parser("repair-worktree", help="restore a checked dirty snapshot")
    repair.add_argument("folder", type=Path, help="failed validation report directory")
    repair.add_argument("--repository", type=Path, default=Path.cwd())
    repair.add_argument("--worktree", required=True, type=Path, help="new detached worktree path")

    return parser.parse_args(argv)


def bound_project(repository, capability, *, revision=None):
    try:
        return projects.select(repository, capability=capability, revision=revision)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(str(exc)) from exc


def project_command(repository, args):
    try:
        capability = getattr(args, "require", None)
        project = projects.select(repository, getattr(args, "project", None), capability=capability)
        if args.command == "bind":
            projects.validate_options(args, project)
            projects.bind(repository, project, args)
        return dict(status="PASS", **projects.info(repository, project, capability))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise CheckBlocked(str(exc)) from exc


def run_check(args: argparse.Namespace) -> dict[str, Any]:
    try:
        if args.command == "unbind":
            from project_registry import unbind

            try:
                return unbind(args.project, args.repository)
            except (ValueError, subprocess.CalledProcessError) as exc:
                raise CheckBlocked(str(exc)) from exc
        if args.command == "check-setup":
            from readiness import diagnose, inventory

            command = Path(sys.argv[0]).absolute()
            default = command.parent if command.is_symlink() else Path.home() / ".local/bin"
            bindir = (args.bin_dir or default).expanduser().absolute()
            if args.all:
                if args.repository:
                    raise CheckError("--all cannot be combined with --repository")
                return inventory(bindir)
            args.repository = args.repository or Path.cwd()
        repository = Path(
            git(args.repository, "rev-parse", "--show-toplevel").stdout.strip()
        ).resolve()
        if args.command == "check-setup":
            return diagnose(repository, bound_project(repository, None), bindir)
        if args.command in ("project", "bind"):
            return project_command(repository, args)
        if args.command == "deliver":
            return deliver(
                repository, args.worktree, args.branch, args.base, args.head, args.previous
            )
        if args.command == "deliver-rewrite":
            return deliver_rewrite(repository, args.worktree, args.branch, args.base,
                                   args.head, args.original)
        if args.command == "merge":
            return merge_series(repository, args.worktree, args.branch, args.base,
                                args.head, args.squash)
        if args.command == "repair-worktree":
            return repair_worktree(repository, args.folder.resolve(), args.worktree.absolute())
        if args.command == "report":
            return check_report(
                repository, args.folder, args.head, args.branch, args.require, args.profile,
                args.target, base=args.base, only=args.only,
            )
        if args.command == "snapshot":
            return check_snapshot(
                repository,
                args.base,
                args.head,
                allow_empty=args.allow_empty,
                require_no_untracked=args.require_no_untracked,
                require_full_checkout=args.require_full_checkout,
                same_tree_as=args.same_tree_as,
            )
        raise CheckError(f"unknown command: {args.command}")
    except (CheckBlocked, OSError) as exc:
        result = {"errors": [str(exc)], "status": "BLOCKED"}
    except CheckError as exc:
        result = {"errors": [str(exc)], "status": "FAIL"}
    return result


def run(argv: list[str]) -> dict[str, Any]:
    try:
        args = parse_args(argv)
    except CheckError as exc:
        return {"errors": [str(exc)], "status": "FAIL"}
    return run_check(args)


def main(argv: list[str]) -> int:
    result = run(argv)
    print(json.dumps(result, sort_keys=True))
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "BLOCKED": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
