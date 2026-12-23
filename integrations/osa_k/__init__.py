"""Use the published OSA-K CLI at the harness gitlink, independently of PATH."""

import os
import subprocess as sp
from dataclasses import dataclass
from pathlib import Path

SUBMODULE = "vendor/osa-k"


@dataclass(frozen=True)
class Kit:
    root: Path
    commit: str

    @property
    def cli(self):
        return str(self.root / "osa-k")


def harness_root():
    return Path(__file__).resolve().parents[2]


def pinned():
    root = harness_root()
    path = root / SUBMODULE
    hint = f"run git -C {root} submodule update --init --checkout {SUBMODULE}"
    if not (path / ".git").exists():
        raise ValueError(f"missing or invalid {SUBMODULE}, {hint}")

    def git(repo, *args):
        return sp.check_output(
            ["git", "--no-lazy-fetch", "-C", repo, *args], text=True,
        ).strip()

    row = git(root, "ls-tree", "HEAD", "--", SUBMODULE)
    if not row.startswith("160000 commit "):
        raise ValueError(f"expected a gitlink for {SUBMODULE}")
    kit = Kit(path, row.split()[2])
    if path.is_symlink() or git(path, "rev-parse", "HEAD") != kit.commit:
        raise ValueError(f"{SUBMODULE} differs from {kit.commit}, {hint}")
    if git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"):
        raise ValueError(f"local edits in {path}, use a separate OSA-K checkout for development")
    if not Path(kit.cli).is_file() or not os.access(kit.cli, os.X_OK):
        raise ValueError(f"missing executable {kit.cli}")
    return kit
