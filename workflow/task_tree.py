"""Private, movable Git checkouts for delegated work."""

import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from git_ops import CheckError, git

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from ori_check.packs import unpack, write_packs  # noqa: E402


def require(ok, message):
    if not ok:
        raise CheckError(message)


def checkout(repo, base, root):
    """Reuse the runner's recursive, local-only export of reachable Git history."""
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        run = Path(tmp)
        packs = run / "packs"
        write_packs(SimpleNamespace(repo=repo, commit=base), packs)
        entries = json.loads((packs / "manifest.json").read_bytes())
        for entry in entries:
            require(not entry["shallow"], f"incomplete history at {repo}/{entry['path']}")
        unpack(run)
        (run / "src").rename(root)
    return {entry["path"]: entry["commit"] for entry in entries}


def snapshot(repo, base, root, *, companion=None):
    if companion:
        root.mkdir()
        return {
            str(Path(name) / path): sha
            for name, (source, rev) in companion.items()
            for path, sha in checkout(source, rev, root / name).items()
        }
    if repo is not None:
        return checkout(repo, base, root)

    # Standalone prompts still need an empty baseline for binary edit patches.
    root.mkdir()
    git(root, "init", "-q", "--template=", "-b", "task")
    git(
        root,
        "-c",
        "user.name=ORI task",
        "-c",
        "user.email=audit@localhost",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "Empty task",
        "--no-gpg-sign",
        "--allow-empty",
    )
    return {".": git(root, "rev-parse", "HEAD").stdout.strip()}


def manifest(root, repos=None):
    """Include ignored files, type changes and symlinks independently of the index."""
    result = {}
    for rel, sha in (repos or {}).items():
        repo = root / rel
        require((repo / ".git").is_dir(), f"missing Git metadata at {rel}")
        require(git(repo, "rev-parse", "HEAD").stdout.strip() == sha, f"changed HEAD at {rel}")
    for folder, dirs, names in os.walk(root, followlinks=False):
        for part in dirs.copy():
            path = os.path.join(folder, part)
            if part == ".git":
                rel = os.path.relpath(folder, root)
                require(rel in (repos or {".": None}), f"unexpected Git repository at {rel}")
                dirs.remove(part)
            elif os.path.islink(path):
                dirs.remove(part)
                names.append(part)
        for part in names:
            path = root / os.path.relpath(os.path.join(folder, part), root)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                value = os.readlink(path)
            else:
                require(stat.S_ISREG(info.st_mode), f"unexpected special file {path}")
                value = hashlib.sha256(path.read_bytes()).hexdigest()
            result[str(path.relative_to(root))] = [
                stat.S_IFMT(info.st_mode) | (info.st_mode & 0o111),
                value,
            ]
    return result
