"""Check source and submodule history before delivery or publication."""

import subprocess

from ori.check.packs import gitlink_store, module_names, object_store
from ori.check.snapshot import SNAPSHOT_SUBJECT
from ori.common.git import CheckBlocked, CheckError, git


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
