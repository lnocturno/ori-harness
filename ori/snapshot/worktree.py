"""Validate a committed checkout or restore a worker's captured input."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ori.check.common import git as git_bytes
from ori.check.packs import unpack
from ori.check.snapshot import check_index_flags, has_untracked
from ori.common.git import CheckBlocked, CheckError, git, git_predicate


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
