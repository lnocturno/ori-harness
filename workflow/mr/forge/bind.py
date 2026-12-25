"""Resolve a bound checkout before accessing a merge request service."""

import subprocess
import sys
from pathlib import Path

from mr.forge.github import GitHub
from mr.forge.gitlab import GitLab
from mr.model import ReviewMessages
from mr.review.messages import Messages

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
import projects  # noqa: E402


def checkout_root(path):
    return Path(subprocess.check_output(
        ["git", "-C", path, "rev-parse", "--show-toplevel"], text=True
    ).rstrip("\n"))


def review_messages(project) -> ReviewMessages:
    return Messages(project.review_language, allowed_attributions=project.allowed_attributions)


def open_forge(path, capability, *, expected=None):
    root = checkout_root(path)
    project = projects.select(root, capability=capability)
    if expected is not None and project.name != expected:
        raise ValueError(f"{root} is bound to {project.name!r}, expected {expected!r}")
    return project, client(root, project)


def client(root, project, *, inventory=False):
    if project.forge == "github":
        return GitHub(root, project.github_repository, inventory=inventory)
    if project.forge == "gitlab":
        return GitLab(root, inventory=inventory)
    raise ValueError(f"{project.name}: unsupported MR forge {project.forge!r}")
