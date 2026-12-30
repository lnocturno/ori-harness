"""Plan host checks locally and evaluate each configured host independently."""

import subprocess
from dataclasses import asdict, dataclass

import projects
from integrations.osa_k import discovery, pinned
from ori.check import readiness
from ori.common.git import CheckBlocked, CheckError
from ori.osak import analyzers, inventory
from ori.osak import plan as osak_plan
from ori.project import registry

from . import inspection
from .config import select_hosts


@dataclass(frozen=True)
class Assessment:
    plan: object
    tasks: list
    checks: object


def assess_project(name, entry, osak):
    root = entry.checkout()
    project = projects.declared_project(root)
    if project is None or project.name != name or "check" not in project.capabilities:
        return None, {}
    data = None
    if osak:
        project = project.for_osak()
        kit = pinned()
        data = discovery.validate(kit.root, root, name, config_dir=project.config_dir)
        data = analyzers.resolve_scans(project, data, kit.root, root)
    checks = project.checks
    plan = checks.plan(name, data)
    run = plan.resolve(None)
    tools = inventory.selection(checks, data, run.scans, root) if osak else {}
    return Assessment(plan, run.tasks, checks), tools


def requirements(args):
    plans, errors = {}, {}
    scans = {name: {} for name in inventory.TOOLS} if not args.project else {}
    if not args.osak or args.project:
        registered = registry.load().projects
        if args.project and args.project not in registered:
            raise CheckError(f"unregistered project {args.project!r}")
        for name in [args.project] if args.project else sorted(registered):
            try:
                assessment, tools = assess_project(name, registered[name], args.osak)
                if assessment:
                    plans[name] = assessment
                    scans.update(tools)
                elif args.project:
                    raise CheckError(f"{name} has no registered check plan")
            except (CheckBlocked, CheckError, ValueError, OSError, subprocess.SubprocessError,
                    ImportError) as exc:
                errors[name] = str(exc)
    packages, commands = {}, set()
    for assessment in plans.values():
        checks = assessment.checks
        commands.update(checks.required_tools)
        for key, modules in checks.packages.items():
            if packages.setdefault(key, modules) != modules:
                raise ValueError(f"conflicting package definitions for {key}")
    if scans:
        commands.update(("make", "gcc"))
    request = dict(tools=sorted(commands), packages=packages, scans=scans,
                   guest=any(a.checks.kunit for a in plans.values()),
                   shared=any(getattr(a.plan, "db_users", ()) for a in plans.values())
                   or (bool(scans) and not args.project))
    return plans, errors, request


def verdict(findings):
    if any(item.state == "UNKNOWN" for item in findings):
        return "UNKNOWN"
    return "BLOCKED" if findings else "READY"


def assess_host(row, host, plans, errors, request, args, size):
    caps = row.get("machine")
    projects = dict.fromkeys([*plans, *errors], "UNKNOWN")
    jobs = dict.fromkeys(plans[args.project].tasks, "UNKNOWN") if args.project in plans else {}
    result = dict(name=row["name"], target=host.target, access=row["access"], runtime="UNKNOWN",
                  projects=projects, jobs=jobs, analyzers={}, issues=[])
    issues = result["issues"]

    def record(findings, scope="host", project=None):
        issues.extend(dict(scope=scope, project=project, **asdict(item)) for item in findings)

    if not caps:
        record([readiness.Finding("inspection", "ssh" if row["access"] != "online" else "probe",
                                  row["error"], "UNKNOWN")])
        return result

    try:
        resolved = host.resolve(caps)
    except ValueError as exc:
        resolved = None
        common = [readiness.Finding("runtime", "limits", str(exc))]
    else:
        result["budget"] = asdict(resolved)
        common = list(readiness.runtime(caps, resolved))
    result["runtime"] = verdict(common)
    record(common)
    for name, assessment in plans.items():
        specific = list(assessment.plan.findings(caps, assessment.tasks,
                                                 budget=resolved, size=size))
        projects[name] = verdict(common + specific)
        record(specific, "osak" if args.osak else "check", name)
        for job in jobs:
            jobs[job] = verdict([item for item in specific if item.stage == job])

    if request["scans"]:
        tools = result["analyzers"] = {key: caps["analyzers"][key] for key in request["scans"]}
        if args.project:
            state = projects[args.project]
        else:
            failures = list(osak_plan.prerequisites(caps, ("make", "gcc")))
            for name in tools:
                failures.extend(osak_plan.analyzer(caps, name))
            record(failures, "osak")
            state = verdict(common + failures)
        ready = sum(tool["state"] == "READY" for tool in tools.values())
        result["osak"] = dict(ready=ready, total=len(tools), state=state)
    return result


def doctor(args):
    return inspect(args, *select_hosts(args))


def inspect(args, config, candidates):
    plans, errors, request = requirements(args)
    names = {host.target: host.name for host in candidates}
    observed = inspection.inspect_hosts(names, request)
    hosts = []
    for host in candidates:
        row = observed[host.target]
        try:
            result = assess_host(row, host, plans, errors, request, args, config.kunit)
        except (KeyError, TypeError) as exc:
            row.pop("machine", None)
            row["error"] = f"incomplete host facts: {exc}"
            result = assess_host(row, host, plans, errors, request, args, config.kunit)
        hosts.append(result)
    issues = [item for row in hosts for item in row["issues"]]
    incomplete = errors or any(issue["state"] == "UNKNOWN" for issue in issues)
    status = "INCOMPLETE" if incomplete else "FAIL" if issues else "PASS"
    return dict(status=status, hosts=hosts, project=args.project,
                osak=args.osak, extended=args.extended, project_errors=errors,
                tasks={name: plan.tasks for name, plan in plans.items()},
                analyzers=list(request["scans"]))
