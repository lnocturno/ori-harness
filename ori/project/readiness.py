"""Inspect workstation capabilities without contacting workers or forges."""

import shutil
import sqlite3
import subprocess

import install
import projects
from ori.check.profile import load_profile
from ori.cli import parse_args
from ori.common.git import CheckBlocked, CheckError, git
from ori.mr.forge.origin import github_project, origin_url, project_from_origin, publication_origin
from ori.project import registry as project_registry
from ori.project.sources import validate_snapshot


def forge_requirements(root, project):
    command = {"github": "gh", "gitlab": "glab"}[project.forge]
    common = [] if shutil.which(command) else [f"{command} is missing from PATH"]
    publish = []
    if project.forge == "gitlab":
        try:
            target = project_from_origin(origin_url(root))
        except (ValueError, CheckBlocked, CheckError) as exc:
            common.append(str(exc))
            return common, publish

        def matches(url):
            return project_from_origin(url) == target
    else:
        def matches(url):
            return github_project(url) == project.github_repository.lower()

    if "publish" in project.capabilities:
        try:
            publication_origin(root, matches)
        except (ValueError, CheckBlocked, CheckError) as exc:
            publish.append(str(exc))
    return common, publish


def registration(root, project, entry):
    if not entry:
        return {}
    ref = entry.ref or (project.base_branch if project else "main")
    git(root, "check-ref-format", "refs/heads/" + ref)
    revision = git(root, "--no-lazy-fetch", "rev-parse", "--verify",
                   "refs/heads/" + ref + "^{commit}").stdout.strip()
    return dict(monitor=entry.monitor, ref=ref, revision=revision)


def diagnose(root, project, bindir, *, entry=None):
    shared, errors, details = install.local_requirements(root, project, bindir)
    metadata = {}
    try:
        if entry is None:
            entry = project_registry.load().projects.get(project.name)
            if entry and entry.repository.resolve() != root:
                entry = None
        metadata = registration(root, project, entry)
    except (OSError, ValueError, sqlite3.Error, CheckBlocked) as exc:
        shared.append(f"cannot resolve registered project: {exc}")
    if "check" in errors:
        errors["check"].extend(errors.get("lint", ()))
        try:
            load_profile(parse_args(["check"]))
        except (OSError, ValueError, KeyError) as exc:
            errors["check"].append(str(exc))
    if "merge" in errors:
        errors["merge"].extend([*errors["dev"], *errors["series"], *errors["check"]])
    if "review" in errors or "publish" in errors:
        common, publication = forge_requirements(root, project)
        if "review" in errors:
            errors["review"].extend(common)
        if "publish" in errors:
            errors["publish"].extend([*common, *publication])
            errors["publish"].extend([*errors["series"], *errors["check"]])
    problems = list(dict.fromkeys([*shared, *(e for issues in errors.values() for e in issues)]))
    readiness = {}
    for name, issues in errors.items():
        reasons = list(dict.fromkeys([*shared, *issues]))
        readiness[name] = dict(status="BLOCKED" if reasons else "PASS", errors=reasons)
    return dict(status="BLOCKED" if problems else "PASS", errors=problems, details=details,
                readiness=readiness, **metadata, **projects.info(root, project))


def inventory(bindir):
    try:
        entries = project_registry.load().projects
    except (ValueError, sqlite3.Error) as exc:
        raise CheckBlocked(str(exc)) from exc
    rows = {}
    for name, entry in sorted(entries.items()):
        try:
            if not (entry.repository / ".git").exists():
                raise CheckBlocked(f"missing checkout at {entry.repository}")
            root = entry.checkout()
            bound = projects.binding(root)
            if bound == name:
                project = projects.select(root)
                if entry.monitor and "review" not in project.capabilities:
                    raise CheckBlocked(f"{name} does not support review")
                rows[name] = diagnose(root, project, bindir, entry=entry)
            elif (bound or entry.monitor or projects.local_setting(root, "harness.projectDir")
                  or projects.local_setting(root, "harness.branchPrefix")):
                raise CheckBlocked(f"expected harness.project={name} at {root}")
            else:
                metadata = registration(root, projects.description(name), entry)
                validate_snapshot(name, root, metadata["revision"])
                rows[name] = dict(status="PASS", project=name, repository=str(root),
                                  audit_only=True, capabilities=[], readiness={}, errors=[],
                                  **metadata)
        except (OSError, ValueError, CheckError, CheckBlocked, subprocess.SubprocessError) as exc:
            rows[name] = dict(status="BLOCKED", errors=[str(exc)])
    ready = all(row["status"] == "PASS" for row in rows.values())
    return dict(status="PASS" if ready else "BLOCKED", projects=rows, checkout=install.revisions())
