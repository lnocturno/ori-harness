"""Plan host checks locally and evaluate each configured route independently."""

import subprocess
from dataclasses import dataclass

import projects
from integrations.osa_k import discovery, pinned
from ori.check import readiness
from ori.check.profile import configured_host, routes
from ori.common.git import CheckBlocked, CheckError
from ori.osak import analyzers, inventory
from ori.project import registry

from . import history, inspection, live


@dataclass(frozen=True)
class Assessment:
    plan: object
    tasks: list
    checks: object


def select_hosts(args):
    data, names = live.configured_hosts(args.config)
    if args.profile:
        if args.profile not in data.get("profiles", {}):
            raise CheckError(f"unknown host profile {args.profile!r}")
        candidates, _ = routes(data, args.profile, osak=args.osak)
    else:
        try:
            candidates = [(name, configured_host(data["hosts"][name], osak=args.osak))
                          for name in names]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"invalid host configuration: {exc}") from exc
    if not args.host:
        return candidates
    selected = [(name, host) for name, host in candidates if name == args.host]
    selected = selected or [(n, h) for n, h in candidates if h.target == args.host]
    if not selected:
        raise CheckError(f"unknown host {args.host!r} in the selected configuration")
    return selected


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


def analyzer_issues(caps):
    errors = {name: [tool["error"]] for name, tool in caps["analyzers"].items()
              if tool["state"] != "READY"}
    common = readiness.missing(caps, ("make", "gcc"))
    try:
        readiness.require_zstd(caps)
    except ValueError as exc:
        common.append(str(exc))
    if not caps["private_mounts"]:
        common.append("private mount namespace unavailable for shared exports")
    if common:
        errors["tools"] = common
    return errors


def evaluate(host, caps, plans, errors, standalone):
    issues = {}
    common = []
    try:
        resolved = host.resolve(caps)
    except ValueError as exc:
        common.append(str(exc))
        resolved = None
    common.extend(readiness.runtime(caps, resolved))
    if common:
        issues["runtime"] = common
    states = {name: "UNKNOWN" for name in errors}
    unknown = any(t["state"] == "UNKNOWN" for t in caps.get("analyzers", {}).values())
    for name, assessment in plans.items():
        if not resolved:
            states[name] = "BLOCKED"
            continue
        found = readiness.problems(assessment.plan, resolved, caps, assessment.tasks)
        for stage, messages in found.items():
            for message in messages:
                if stage != "runtime" or message not in common:
                    issues.setdefault(f"{name}/{stage}", []).append(message)
        states[name] = "BLOCKED" if found else "READY"
        if unknown and not standalone:
            states[name] = "UNKNOWN"
    if standalone:
        for tool, messages in analyzer_issues(caps).items():
            issues[f"osak/{tool}"] = messages
    return states, issues


def doctor(args):
    candidates = select_hosts(args)
    plans, errors, request = requirements(args)
    names = {host.target: name for name, host in candidates}
    observed = inspection.inspect_hosts(names, request)
    latest = history.last_passes(names, "osak" if args.osak else "check") if args.extended else {}
    hosts = []
    for name, host in candidates:
        row = dict(observed[host.target], name=name)
        states = dict.fromkeys([*plans, *errors], "UNKNOWN")
        issues = {}
        if "machine" in row:
            try:
                states, issues = evaluate(host, row["machine"], plans, errors, not args.project)
            except (KeyError, TypeError) as exc:
                row.pop("machine")
                row["error"] = f"incomplete host facts: {exc}"
        row.update(projects=states, issues=issues, last_pass=latest.get(host.target, {}))
        unknown = ("error" in row or errors or any(
            t["state"] == "UNKNOWN" for t in row.get("machine", {}).get("analyzers", {}).values()))
        row["state"] = "UNKNOWN" if unknown else "BLOCKED" if issues else "READY"
        hosts.append(row)
    status = "INCOMPLETE" if any(h["state"] == "UNKNOWN" for h in hosts) else (
        "FAIL" if any(h["state"] == "BLOCKED" for h in hosts) else "PASS")
    return dict(status=status, hosts=hosts, profile=args.profile, project=args.project,
                osak=args.osak, extended=args.extended, project_errors=errors,
                tasks={name: plan.tasks for name, plan in plans.items()},
                analyzers=list(request["scans"]))
