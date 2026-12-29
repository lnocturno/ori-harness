"""Kimi Code model selection, sandboxed CLI and per-session usage records."""

import os
import re
import tomllib
from functools import partial
from pathlib import Path

from ori.common.git import CheckError, git
from ori.common.task_tree import require

from .session import response


def kimi_home():
    return Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code").resolve()


def latest_model(home):
    """Prefer the newest standard Kimi Code release, then Pro within a release."""
    config = tomllib.loads((home / "config.toml").read_text())
    releases = {}
    for alias, spec in config.get("models", {}).items():
        match = re.fullmatch(r"kimi-code/k(\d+(?:\.\d+)*)(-pro)?", alias)
        if not match or spec.get("model") != alias.split("/")[1]:
            continue
        if spec.get("provider") != "managed:kimi-code":
            continue
        version = tuple(int(part) for part in match[1].split("."))
        releases[alias] = (version, bool(match[2]))
    require(releases, "no versioned standard Kimi Code models configured, specify --model")
    return max(releases, key=releases.get)


def validate(home, model, effort):
    config = tomllib.loads((home / "config.toml").read_text())
    spec = config.get("models", {}).get(model)
    if not spec:
        raise CheckError(f"unknown Kimi model alias {model}")
    if "support_efforts" in spec and effort not in spec["support_efforts"]:
        raise CheckError(f"Kimi model {model} does not support effort {effort}")
    thinking = config.get("thinking", {})
    effective = thinking.get("effort") or spec.get("default_effort")
    if thinking.get("enabled") is False or effective != effort:
        raise CheckError(f"enable Kimi thinking with effort {effort} before starting the task")


def settings(model, effort, *, resolve):
    """Leave offline plans independent of the local model catalog."""
    if resolve and model is None:
        model = latest_model(kimi_home())
    return model, "high" if effort is None else effort


def prepare(root, prompt, folder, settings):
    """Pin the response reader to the same home and settings as the command."""
    home = kimi_home()
    model = settings["model"]
    validate(home, model, settings["effort"])
    mounts = []
    if repo := settings.get("review_repository"):
        # The private /tmp can hide the grant, snapshot and original checkout.
        # Mount the assignment directory itself to share the coordinator's lock.
        # Linked worktrees keep their administrative files and objects outside
        # the checkout. Restore the common directory before its child Git dir.
        git_dirs = git(Path(repo), "rev-parse", "--path-format=absolute",
                       "--git-common-dir", "--git-dir").stdout.splitlines()
        # A reference clone can borrow the pinned commits from another
        # object database, including through transitive alternates.
        counts = git(Path(repo), "-c", "core.quotePath=false", "count-objects", "-v")
        alternates = [line.removeprefix("alternate: ") for line in counts.stdout.splitlines()
                      if line.startswith("alternate: ")]
        for path in dict.fromkeys((repo, *git_dirs, *alternates, str(root.parent))):
            mounts.extend(["--ro-bind", path, path])
    if settings.get("observations"):
        output_dir = str(root.parent / "observations")
        mounts.extend(["--bind", output_dir, output_dir])
    if not settings.get("read_only"):
        for path in settings.get("repositories", {".": None}):
            protected = root / path
            if path == settings.get("edit_root", "."):
                if settings.get("git_series"):
                    continue
                protected /= ".git"
            mounts.extend(["--ro-bind", str(protected), str(protected)])
    if len(prompt.encode()) > 64000:
        mounts.extend(["--ro-bind", str(folder / "prompt.txt"), "/tmp/ori-task.txt"])
        prompt = "Read /tmp/ori-task.txt for your full assignment and carry it out."
    if settings.get("git_series"):
        skills = Path(__file__).resolve().parents[3] / "skills"
    else:
        skills = folder / "skills"
        skills.mkdir()
    # Allow writes only in the editor checkout, temporary storage and Kimi state.
    command = [
        "bwrap",
        "--die-with-parent",
        "--unshare-pid",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--bind",
        str(home),
        str(home),
        "--ro-bind" if settings.get("read_only") else "--bind",
        str(root),
        str(root),
        *mounts,
        "--setenv",
        "GIT_OPTIONAL_LOCKS",
        "0",
        "--chdir",
        str(root),
        "--",
        "kimi",
        "-m",
        model,
        "--skills-dir",
        str(skills),
        "--output-format",
        "stream-json",
        "-p",
        prompt,
    ]
    reader = partial(response, home=home, model=model, effort=settings["effort"])
    return command, "", reader
