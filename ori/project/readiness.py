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

from . import inventory, registry
from .installation import ROOT
from .sources import validate_snapshot
from .workstation import Workstation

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
    """Keep local components distinct from the workflows they can block."""
    capabilities = project.capabilities
    checks = {"adapter": []}
    if projects.binding(root) is None:
        command = shlex.join(["ori", "project", "bind", str(project.directory or project.name),
                              str(root)])
        checks["adapter"].append(Finding("local", "binding", f"Missing binding. Run {command}"))
    for capability in projects.GUIDED_CAPABILITIES:
        if capability in capabilities:
            guides = checks.setdefault("guides", [])
            try:
                project.guide(capability)
            except ValueError as exc:
                guides.append(Finding(capability, "guide", str(exc)))
    if project.prerequisites.skills:
        checks["skills"] = list(station.project_skills(project))
    for name in project.prerequisites.tools:
        if not station.tool(name):
            checks["adapter"].append(Finding("local", name, f"{name}: missing from PATH"))
    problems = []
    project.prerequisites.check(root, problems)
    checks["adapter"].extend(Finding("local", "executable", problem) for problem in problems)
    if project.lint:
        problems = []
        project.lint.check(root, problems, details)
        checks["lint"] = [Finding("lint", "configuration", problem) for problem in problems]
    if "review" in capabilities or "publish" in capabilities:
        checks["forge"] = list(forge_requirements(root, project, station))
    if ("review" in capabilities and project.kernel_review
            and not (ROOT / "vendor/review-prompts/kernel/review-core.md").is_file()):
        checks["guides"].append(Finding("review", "review-prompts", "kernel references missing. "
                                       "Run git submodule update --init vendor/review-prompts"))
    return checks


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
    if project:
        registry.verify_owner(name, root, row["revision"])
    else:
        validate_snapshot(name, root, row["revision"])


def verdict(issues):
    states = {issue["state"] for issue in issues}
    if "UNKNOWN" in states:
        return "UNKNOWN"
    return "BLOCKED" if states else "READY"


def summarize(checks):
    return {name: verdict(map(asdict, findings)) for name, findings in checks.items()}


def report(row, checks, shared=()):
    capabilities = row.get("capabilities", [])
    issues = []
    findings = [(key, issue) for key, items in checks.items() for issue in items]
    findings.extend(("installation", issue) for issue in shared)
    for component, finding in findings:
        stage = finding.stage
        affected = [name for name in capabilities if stage in ("local", name)
                    or name in DEPENDENTS.get(stage, ())]
        if component != "installation" or affected:
            issues.append(dict(**asdict(finding), affected=affected, component=component))
    readiness = {name: verdict(i for i in issues if name in i["affected"])
                 for name in capabilities}
    return dict(**row, status=verdict(issues), readiness=readiness, issues=issues,
                checks=summarize(checks))


def failure(stage, exc):
    state = "BLOCKED" if isinstance(exc, (ValueError, CheckError, FileNotFoundError)) else "UNKNOWN"
    return Finding("local", stage, str(exc), state)


def diagnose(root, project, station, *, entry=None, name=None):
    """The installer can inspect a candidate worktree before registration."""
    row = dict(project=name, repository=str(root), audit_only=True, capabilities=[], details=[])
    checks = {"checkout": []}
    shared = []
    if project:
        row = dict(**projects.info(root, project), details=[])
        shared = station.requirements(project)
        checks.update(requirements(root, project, station, row["details"]))
    if entry:
        if project and ("review" in project.capabilities or entry.reviews or entry.autofix):
            automation = checks["automation"] = []
            if entry.reviews and "review" not in project.capabilities:
                automation.append(Finding("automation", "review", f"{name} cannot review"))
            if entry.autofix and not supports_autofix(project):
                automation.append(Finding("automation", "autofix", f"{name} cannot autofix"))
        try:
            registration(root, name, project, entry, row)
        except inventory.ERRORS as exc:
            checks["checkout"].append(failure("registration", exc))
    return report(row, checks, shared)


def inspect_projects(args):
    command = Path(sys.argv[0]).absolute()
    station = Workstation(command.parent if command.is_symlink() else Path.home() / ".local/bin")
    rows = {}
    for target in inventory.targets(args.name):
        name, entry = target.name, target.entry
        try:
            root = target.checkout()
        except inventory.ERRORS as exc:
            if entry is None:
                raise
            row = dict(project=name, repository=str(entry.repository))
            rows[name] = report(row, {"checkout": [failure("checkout", exc)]})
            continue
        try:
            project = target.project(root)
            if project:
                name = project.name
            rows[name] = diagnose(root, project, station, entry=entry, name=name)
        except inventory.ERRORS as exc:
            if entry is None:
                raise
            row = dict(project=name, repository=str(root))
            rows[name] = report(row, {"checkout": [], "adapter": [failure("adapter", exc)]})
    installation = summarize(station.shared)
    issues = [dict(component=key, **asdict(issue))
              for key, items in station.shared.items() for issue in items]
    states = {row["status"] for row in rows.values()} | set(installation.values())
    status = "INCOMPLETE" if "UNKNOWN" in states else "FAIL" if "BLOCKED" in states else "PASS"
    result = dict(status=status, projects=rows, focused=bool(args.name),
                  installation=installation, issues=issues)
    if args.extended:
        result.update(station.details())
    return result
