"""Git operations shared by snapshot validation, lint and publication."""

import subprocess
from pathlib import Path


class CheckError(Exception):
    """An invalid check input or repository diagnostic."""


class CheckBlocked(Exception):
    """An unavailable prerequisite that prevents a reliable check."""


def git_failure(args: tuple[str, ...], detail: str) -> str:
    message = f"git command failed: {' '.join(args)}"
    return f"{message}: {detail}" if detail else message


def git(
    repository: Path, *args: str, check: bool = True, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repository), *args],
            check=check,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        raise CheckBlocked(git_failure(args, detail)) from exc


def resolve_revision(repository: Path, ref: str) -> str:
    """Pin a local Git revision to a commit without fetching missing objects."""
    return git(
        repository, "--no-lazy-fetch", "rev-parse", "--verify", "--end-of-options",
        ref + "^{commit}",
    ).stdout.strip()


def worktrees(path: Path):
    listing = git(path, "worktree", "list", "--porcelain", "-z").stdout
    return [Path(row[9:]) for row in listing.split("\0") if row.startswith("worktree ")]


def main_checkout(path: Path) -> Path:
    """Use the main checkout even when setup runs from a disposable worktree."""
    return worktrees(path)[0].resolve()


def git_predicate(repository: Path, *args: str) -> bool:
    result = git(repository, *args, check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise CheckBlocked(git_failure(args, result.stderr.strip()))


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CheckBlocked(f"cannot read {path}: {exc}") from exc
    except UnicodeError as exc:
        raise CheckError(f"cannot read {path}: {exc}") from exc
