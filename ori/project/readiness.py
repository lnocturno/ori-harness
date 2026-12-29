"""Evaluate local requirements and their impact on each supported workflow."""

import shlex
import sys
from dataclasses import asdict
from pathlib import Path

import projects
from ori.check.readiness import Finding
from ori.common.git import CheckBlocked, CheckError, git
from ori.mr.dispatcher import supports_autofix
from ori.mr.forge.origin import github_project, origin_url, project_from_origin, publication_origin

from . import inventory
from .installation import ROOT, project_links
from .sources import validate_snapshot
from .workstation import Workstation, links, revisions

# A finding belongs to one stage. Propagate its impact without copying its description.
DEPENDENTS = {
    "forge": ("review", "publish"),
    "dev": ("merge",),
    "series": ("merge", "publish"),
    "lint": ("check", "merge", "publish"),
    "check": ("merge", "publish"),
}


def forge_requirements(root, project, station):
    command = {"github": "gh", "gitlab": "glab"}[project.forge]
    if not station.tool(command):
        yield Finding("forge", command, f"{command} is missing from PATH")
    if project.forge == "gitlab":
        try:
            target = project_from_origin(origin_url(root))
        except (ValueError, CheckBlocked, CheckError) as exc:
            yield Finding("forge", "origin", str(exc))
            return

        def matches(url):
            return project_from_origin(url) == target
    else:
        def matches(url):
            return github_project(url) == project.github_repository.lower()

    if "publish" in project.capabilities:
        try:
            publication_origin(root, matches)
        except (ValueError, CheckBlocked, CheckError) as exc:
            yield Finding("publish", "origin", str(exc))


def requirements(root, project, station, details):
    capabilities = project.capabilities
    for issue in station.installation:
        if issue.stage == "local" or issue.stage in capabilities:
            yield issue
    if projects.binding(root) is None:
        command = shlex.join(["ori", "project", "bind", str(project.directory or project.name),
                              str(root)])
        yield Finding("local", "binding", f"missing harness.project. Run {command}")
    for capability in projects.GUIDED_CAPABILITIES:
        if capability in capabilities:
            try:
                project.guide(capability)
            except ValueError as exc:
                yield Finding(capability, "guide", str(exc))
    yield from links(project_links(Path.home(), project))
    for name in project.prerequisites.tools:
        if not station.tool(name):
            yield Finding("local", name, f"{name}: missing from PATH")
    problems = []
    project.prerequisites.check(root, problems)
    for problem in problems:
        yield Finding("local", "executable", problem)
    if project.lint:
        problems = []
        project.lint.check(root, problems, details)
        for problem in problems:
            yield Finding("lint", "configuration", problem)
    if "check" in capabilities:
        yield from station.hosts
    if "review" in capabilities:
        yield from station.review
        if (project.kernel_review
                and not (ROOT / "vendor/review-prompts/kernel/review-core.md").is_file()):
            yield Finding("review", "review-prompts", "kernel references missing; "
                          "run git submodule update --init vendor/review-prompts")
    if "review" in capabilities or "publish" in capabilities:
        yield from forge_requirements(root, project, station)


def registration(root, name, project, entry, row):
    row.update(inventory.policy(name, entry, project))
    ref = row["ref"]
    branch = "refs/heads/" + ref
    if git(root, "check-ref-format", branch, check=False).returncode:
        raise ValueError(f"invalid registered branch {ref}")
    result = git(root, "--no-lazy-fetch", "rev-parse", "--verify", "--quiet",
                 branch + "^{commit}", check=False)
    if result.returncode == 1:
        raise ValueError(f"missing local branch {ref} at {root}")
    if result.returncode:
        raise CheckBlocked(result.stderr.strip())
    row["revision"] = result.stdout.strip()
    if not project:
        validate_snapshot(name, root, row["revision"])


def verdict(issues):
    states = {issue["state"] for issue in issues}
    if "UNKNOWN" in states:
        return "UNKNOWN"
    return "BLOCKED" if states else "READY"


def report(row, findings):
    capabilities = row.get("capabilities", [])
    issues = []
    for finding in findings:
        stage = finding.stage
        affected = [name for name in capabilities if stage in ("local", name)
                    or name in DEPENDENTS.get(stage, ())]
        issues.append(dict(**asdict(finding), affected=affected))
    readiness = {name: verdict(i for i in issues if name in i["affected"])
                 for name in capabilities}
    return dict(**row, status=verdict(issues), readiness=readiness, issues=issues)


def failure(stage, exc):
    state = "BLOCKED" if isinstance(exc, (ValueError, CheckError, FileNotFoundError)) else "UNKNOWN"
    return Finding("local", stage, str(exc), state)


def diagnose(root, project, station, *, entry=None, name=None):
    """The installer can inspect a candidate worktree before registration."""
    row = dict(project=name, repository=str(root), audit_only=True, capabilities=[], details=[])
    findings = []
    if project:
        row = dict(**projects.info(root, project), details=[])
        findings.extend(requirements(root, project, station, row["details"]))
    if entry:
        if entry.reviews and "review" not in row["capabilities"]:
            findings.append(Finding("automation", "review", f"{name} does not support review"))
        if entry.autofix and (not project or not supports_autofix(project)):
            findings.append(Finding("automation", "autofix", f"{name} does not support autofix"))
        try:
            registration(root, name, project, entry, row)
        except inventory.ERRORS as exc:
            findings.append(failure("registration", exc))
    return report(row, findings)


def inspect_projects(args):
    command = Path(sys.argv[0]).absolute()
    station = Workstation(command.parent if command.is_symlink() else Path.home() / ".local/bin")
    rows = {}
    if args.name == ".":
        root = inventory.current()
        project = projects.select(root)
        rows[project.name] = diagnose(root, project, station)
    else:
        for name, entry in sorted(inventory.entries(args.name).items()):
            try:
                root, project = inventory.resolve(name, entry)
                rows[name] = diagnose(root, project, station, entry=entry, name=name)
            except inventory.ERRORS as exc:
                row = dict(project=name, repository=str(entry.repository))
                rows[name] = report(row, [failure("checkout", exc)])
    states = {row["status"] for row in rows.values()}
    status = "INCOMPLETE" if "UNKNOWN" in states else "FAIL" if "BLOCKED" in states else "PASS"
    result = dict(status=status, projects=rows, focused=bool(args.name))
    if args.extended:
        result.update(checkout=revisions(), tools=station.tools, bin_dir=str(station.bindir))
    return result
