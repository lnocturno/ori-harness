import os
import subprocess as sp
from dataclasses import dataclass
from pathlib import Path

from .common import git, oid
from .packs import gitlink_store, module_names, object_store

SNAPSHOT_SUBJECT = "Snapshot working tree for local validation"


@dataclass(frozen=True)
class Source:
    repo: Path
    head: str
    commit: str


def series_base(root, head, project, base):
    if base:
        revision = git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}")
        sha = revision.decode().strip()
        git(root, "merge-base", "--is-ancestor", sha, head)
        return sha
    branch = "refs/heads/" + project.base_branch
    if sp.run(["git", "-C", root, "show-ref", "--verify", "--quiet", branch]).returncode:
        branch = "refs/remotes/origin/" + project.base_branch
    bases = git(root, "merge-base", "--all", branch, head).decode().splitlines()
    if len(bases) != 1:
        raise ValueError("specify a unique series base with --base")
    return bases[0]


def populated_module(path):
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f"expected a directory at submodule path: {path}")
    if (path / ".git").exists():
        return True
    # Git status can report a clean gitlink even with local files in this directory.
    if path.is_dir() and any(path.iterdir()):
        raise ValueError(f"uninitialized submodule contains local files: {path}")
    return False


def check_index_flags(root, *, require_full=False):
    """Validate index flags and return the root and all populated submodules."""
    roots = [root]
    entries = git(root, "--no-optional-locks", "ls-files", "-v", "--stage", "-z")
    for row in entries.split(b"\0"):
        if not row:
            continue
        flag, record = row.split(b" ", 1)
        if flag == b"H" and not record.startswith(b"160000 "):
            continue
        path = root / os.fsdecode(record.split(b"\t", 1)[1])
        if flag.islower():
            raise ValueError(f"cannot verify assume-unchanged entry: {path}")
        if flag == b"S":
            if require_full:
                raise ValueError(f"need a full checkout, found skip-worktree: {path}")
            if os.path.lexists(path):
                raise ValueError(f"cannot verify populated skip-worktree entry: {path}")
        if record.startswith(b"160000 ") and populated_module(path):
            roots.extend(check_index_flags(path, require_full=require_full))
    return roots


def has_untracked(roots):
    # A parent status does not force its untracked mode on the child Git process.
    return any(git(root, "ls-files", "--others", "--exclude-standard", "-z") for root in roots)


def input_revision(root, ref):
    revision = ref if ref is not None else "HEAD"
    head = git(root, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
    head = head.decode().strip()
    if ref is not None:
        return head, False
    roots = check_index_flags(root)
    dirty = git(
        root,
        "--no-optional-locks",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=no",
        "--ignore-submodules=none",
    )
    return head, bool(dirty) or has_untracked(roots)


def reject_private_inputs(root, revision, paths):
    """Source exports include reachable history, even files deleted before HEAD."""
    if not paths:
        return
    head, dirty = revision
    if git(root, "--no-lazy-fetch", "--no-replace-objects", "rev-list", "--full-history", "-1",
           head, "--", *paths):
        raise ValueError("selected history includes private files, refusing transfer")
    if dirty and git(root, "ls-files", "--cached", "--others", "--exclude-standard", "--", *paths):
        raise ValueError("working snapshot includes private files, refusing transfer")


def select_source(root, ref, scratch, *, revision=None):
    head, dirty = revision if revision is not None else input_revision(root, ref)
    if dirty:
        return Source(scratch, head, snapshot(root, scratch, head))
    return Source(root, head, head)


def snapshot(src, dst, head=None):
    """An isolated index makes new files visible to git-ls-files based analyzers."""
    if git(src, "ls-files", "-u"):
        raise ValueError(f"unresolved index entries in {src}")
    if head is None:
        head = oid(src)
    sp.run(["git", "clone", "-q", "--shared", "--no-checkout", "--", src, dst], check=True)
    git(dst, "update-ref", "--no-deref", "HEAD", head)
    git(dst, "read-tree", head)
    links = {}
    tracked = set()
    skipped = []
    for row in git(src, "ls-files", "-t", "--stage", "-z").split(b"\0"):
        if not row:
            continue
        flag, record = row.split(b" ", 1)
        meta, path = record.split(b"\t", 1)
        if meta.startswith(b"160000 "):
            links[os.fsdecode(path)] = meta.split()[1].decode()
        elif flag == b"S" and not os.path.lexists(src / os.fsdecode(path)):
            skipped.append(path)
        else:
            tracked.add(path)
    files = []
    others = git(src, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
    for entry in tracked.union(others):
        if not entry or os.fsdecode(entry) in links:
            continue
        path = src / os.fsdecode(entry)
        if not path.parent.resolve().is_relative_to(src):
            raise ValueError(f"working tree path escapes checkout: {path}")
        if path.is_symlink() or path.is_file():
            files.append(entry)
        elif entry in tracked and path.is_dir() and not os.path.lexists(path / ".git"):
            # The old file was removed. Its replacement's children appear in --others.
            continue
        elif path.exists():
            raise ValueError(f"untracked repository or special file: {path}")
    sp.run(
        ["rsync", "-altp", "--from0", "--files-from=-", "--", str(src) + "/", str(dst) + "/"],
        input=b"\0".join(files) + b"\0",
        check=True,
    )
    names = None
    for rel, revision in links.items():
        child = src / rel
        if populated_module(child):
            snapshot(child, dst / rel)
        else:
            # Raw linked worktrees may have no checkout for an unchanged gitlink.
            if names is None:
                store = object_store(src)
                config = src / ".gitmodules"
                # The index supplies :.gitmodules outside a sparse checkout.
                names = module_names(store, "", worktree_file=config if config.is_file() else None)
            if rel not in names:
                raise ValueError(f"missing .gitmodules entry for {rel}")
            storage = gitlink_store(store, rel, names[rel], revision)
            sp.run(["git", "clone", "-q", "--shared", "-n", "--", storage, dst / rel], check=True)
            git(dst / rel, "checkout", "-q", "--detach", revision)
    # Read skipped blobs from the source index, even when only that index refers to them.
    if skipped:
        sp.run(
            ["git", "-C", src, "checkout-index", "--ignore-skip-worktree-bits",
             "--prefix=" + str(dst.absolute()) + "/", "-z", "--stdin"],
            input=b"\0".join(skipped) + b"\0",
            check=True,
        )
        files.extend(skipped)
    # Stage files selected by the source index even if a new ignore rule matches them.
    git(dst, "add", "-A", "--", ".")
    if files:
        sp.run(
            [
                "git",
                "-C",
                dst,
                "--literal-pathspecs",
                "add",
                "-f",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
            ],
            input=b"\0".join(files) + b"\0",
            check=True,
        )
    # The gitlink must name the captured child even when .gitmodules hides its changes.
    for rel in links:
        git(dst, "update-index", "--add", "--cacheinfo", "160000", oid(dst / rel), rel)
    if oid(src) != head:
        raise RuntimeError(f"HEAD changed while capturing {src}")
    if git(dst, "diff", "--ignore-submodules=none", "--cached", "--name-only", "-z", head):
        # Identical input, including WIP, should produce the same module build identity.
        stamp = git(src, "show", "-s", "--format=%cI", head).decode().strip()
        git(
            dst,
            "-c",
            "user.name=ORI check",
            "-c",
            "user.email=local@localhost",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-qm",
            SNAPSHOT_SUBJECT,
            env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp},
        )
    return oid(dst)
