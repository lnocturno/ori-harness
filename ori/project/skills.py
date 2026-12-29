"""Describe public entry points and project skills from their installation sources."""

from pathlib import Path

from ori.agents.codex.lint import metadata_field
from ori.mr.dispatcher import supports_autofix

from . import inventory
from .installation import skill_links

WORKFLOWS = {
    "ori-dev": "dev",
    "ori-series": "series",
    "ori-series-finish": "check",
    "ori-mr-publish": "publish",
    "ori-mr-review": "review",
}


def applicable(name, project):
    capabilities = project.capabilities if project else ()
    if name in WORKFLOWS:
        return WORKFLOWS[name] in capabilities
    if name == "ori-series-osak":
        return "check" in capabilities and project.supports_osak
    if name == "ori-mr-autofix":
        return project and supports_autofix(project)
    if name == "ori-mr-fix":
        return {"dev", "review"}.issubset(capabilities)
    if name == "ori-mr-dispatcher":
        return "review" in capabilities
    if name == "ori-audit-fix":
        return "dev" in capabilities
    return True


def group(name):
    if name.startswith("ori-mr-"):
        return "Merge requests"
    if name.startswith("ori-audit") or name == "ori-journal-triage":
        return "Audit"
    return "Delegation" if name == "ori-delegate" else "Development"


def description(source):
    metadata = source / "agents/openai.yaml"
    if metadata.is_file():
        value = metadata_field(metadata.read_text(), "interface", "short_description")
        if value:
            return value.strip("\"'")
    lines = (source / "SKILL.md").read_text().splitlines()
    if lines and lines[0] == "---":
        for line in lines[1:]:
            if line == "---":
                break
            if line.startswith("description:"):
                return line.partition(":")[2].strip().strip("\"'")
    return ""


def inspect(project=None):
    for source, target in skill_links(Path.home(), project):
        summary = ""
        state = "invalid"
        try:
            if source.resolve() == source and (source / "SKILL.md").is_file():
                summary = description(source)
                if target.is_symlink():
                    if target.resolve() == source:
                        state = "installed"
                elif not target.exists():
                    state = "missing"
        except (OSError, RuntimeError, UnicodeError):
            state = "invalid"
        yield dict(name=target.name, group=project.name if project else group(target.name),
                   path=str(source / "SKILL.md"), link=str(target), state=state,
                   description=summary)


def catalog(args):
    shared = list(inspect())
    extra, errors = [], {}
    selected = args.name
    for target in inventory.targets(args.name):
        try:
            project = target.project(target.checkout())
            if args.name:
                selected = project.name if project else target.name
                shared = [item for item in shared if applicable(item["name"], project)]
            if project:
                extra.extend(inspect(project))
        except inventory.ERRORS as exc:
            if target.entry is None:
                raise
            errors[target.name] = str(exc)
            if args.name:
                shared = []
    return dict(status="INCOMPLETE" if errors else "PASS", project=selected,
                skills=shared + extra, extended=args.extended, errors=errors)
