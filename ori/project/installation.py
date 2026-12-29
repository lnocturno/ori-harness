"""Expected workstation files shared by setup and diagnostics."""

import hashlib
from pathlib import Path

from ori.entry_points import HARNESS_ENTRY_POINTS

ROOT = Path(__file__).resolve().parents[2]


def personal_links(home, bindir):
    return [(ROOT / "bin/ori", bindir / "ori"), *skill_links(home)]


def skill_links(home, project=None):
    if project:
        directory = project.directory or ROOT / "projects" / project.name
        names = project.prerequisites.skills
    else:
        directory = ROOT
        names = sorted(HARNESS_ENTRY_POINTS)
    for name in names:
        if project and name in HARNESS_ENTRY_POINTS:
            raise ValueError(f"reserved harness skill: {name}")
        yield directory / "skills" / name, home / ".agents/skills" / name


def project_links(home, project):
    if not project:
        return
    for source, target in skill_links(home, project):
        if source.resolve() != source or not (source / "SKILL.md").is_file():
            raise ValueError(f"expected project skill at {source}")
        yield source, target


def role_copy(body):
    # Only an intact managed copy may be refreshed.
    digest = hashlib.sha256(body).hexdigest()
    return f"# Installed by ori-harness (sha256 {digest})\n".encode() + body


def source_available(source):
    if source.parent == ROOT / "skills":
        return (source / "SKILL.md").is_file()
    return source.exists()
