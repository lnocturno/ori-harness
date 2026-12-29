"""Expected workstation files shared by setup and diagnostics."""

import hashlib
from pathlib import Path

from ori.entry_points import HARNESS_ENTRY_POINTS

ROOT = Path(__file__).resolve().parents[2]


def personal_links(home, bindir):
    links = [(ROOT / "bin/ori", bindir / "ori")]
    for name in sorted(HARNESS_ENTRY_POINTS):
        skill = ROOT / "skills" / name
        links.append((skill, home / ".agents/skills" / name))
    return links


def project_links(home, project):
    if not project:
        return
    for name in project.prerequisites.skills:
        if name in HARNESS_ENTRY_POINTS:
            raise ValueError(f"reserved harness skill: {name}")
        directory = project.directory or ROOT / "projects" / project.name
        source = directory / "skills" / name
        if source.resolve() != source or not (source / "SKILL.md").is_file():
            raise ValueError(f"expected project skill at {source}")
        yield source, home / ".agents/skills" / name


def role_copy(body):
    # Only an intact managed copy may be refreshed.
    digest = hashlib.sha256(body).hexdigest()
    return f"# Installed by ori-harness (sha256 {digest})\n".encode() + body


def source_available(source):
    if source.parent == ROOT / "skills":
        return (source / "SKILL.md").is_file()
    return source.exists()
