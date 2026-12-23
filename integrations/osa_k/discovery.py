"""Discover checks without launching the project and probe their prerequisites."""

import json
import re
import subprocess as sp

from . import cli
from .cli import DEFAULT_CONFIG, config_args, project_response, version_check

# Include tools from the full scan inventory in the identity of partial reruns.
WORKER_TOOLS = ("spatch", "sparse", "smatch", "cppcheck", "clang-tidy", "clang")


def validate(drivers, root, project, *, env=None, config_dir=DEFAULT_CONFIG):
    """Use the same static inventory locally and remotely. Probe selected jobs on the host."""
    cmd = [str(drivers / "osa-k"), "project", "validate",
           "--root", str(root), "--project", project, *config_args(config_dir)]
    data = cli.verified(cmd, cwd=root, env=env)
    capabilities(data, project)
    return data


def project_command(kit, action, root, project, scans, config_dir, database=None):
    cmd = [str(kit), "project", action, "--root", str(root), "--project", project,
           *config_args(config_dir)]
    for name in sorted(scans):
        cmd.extend(["--analyzer", name])
    if database:
        cmd.extend(["--compile-commands", str(database),
                    "--compile-manifest", str(database.with_name("export.json"))])
    return cmd


def plan(drivers, root, project, scans, inventory, *, env=None):
    if not scans:
        raise ValueError("no enabled analyzers after project exclusions")
    cmd = project_command(drivers / "osa-k", "plan", root, project.name, scans, project.config_dir)
    data = cli.verified(cmd, cwd=root, env=env)
    validate_plan(data, inventory, scans)
    return data


def validate_plan(data, inventory, scans):
    project_response(data, inventory["project"])
    checks, consumers = data.get("checks"), data.get("consumers")
    scope = data.get("export_scope")
    if (not names_valid(inventory.get("build_variables"))
            or not isinstance(checks, dict) or set(checks) != set(scans)
            or not names_valid(consumers) or not set(consumers) <= set(scans)
            or scope not in (inventory["compile_scopes"] if consumers else [None])):
        raise ValueError("inconsistent OSA-K execution plan")
    for name, row in checks.items():
        if (not isinstance(row, dict) or not isinstance(row.get("family"), str)
                or row.get("selection") != {"mode": "full"}
                or not names_valid(row.get("operations"))):
            raise ValueError(f"{name}: invalid full scan plan")
        limit = row.get("max_jobs", 0)
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError(f"{name}: invalid OSA-K max_jobs")


def overrides(inventory, scans):
    if not scans:
        return []
    specs = inventory["capabilities"]
    return sorted({key for name in scans if (key := specs[name]["requirements"].get("override"))})


def probe_command(kit, root, project, scans, database=None):
    return [*project_command(kit, "probe", root, project.name, scans,
                             project.config_dir, database), "--format", "json"]


def require_observation(name, row):
    if (not isinstance(row, dict) or not names_valid(row.get("deferred"))
            or not isinstance(row.get("observed_sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", row["observed_sha256"])):
        raise ValueError(f"{name}: missing OSA-K observation")


def verify_probe(data, scans, inventory, status=0, *, supplied=False, optional=False):
    """Only explicit absence of all blocking tool prerequisites permits a local skip."""
    project = inventory["project"]
    version_check(data)
    rows, errors = data.get("analyzers"), data.get("errors")
    if not isinstance(rows, dict) or not isinstance(errors, list):
        raise ValueError("invalid OSA-K environment probe")
    problems = list(errors)
    for name, row in rows.items():
        if not isinstance(row, dict) or not isinstance(row.get("errors"), list):
            raise ValueError(f"{name}: invalid probe result")
        problems.extend(row["errors"])
    if problems:
        if not all(isinstance(e, dict) and all(isinstance(e.get(k), str) and e[k]
                   for k in ("kind", "state", "name", "message")) for e in problems):
            raise ValueError("malformed OSA-K probe error")
        reason = "; ".join(f"{e['kind']}/{e['state']} {e['name']}: {e['message']}"
                           for e in problems)
        if (optional and status == 2 and data.get("project") == project
                and rows.keys() == set(scans)
                and all(row["errors"] and row.get("deferred") == []
                        and "observed_sha256" in row and row["observed_sha256"] is None
                        for row in rows.values())
                and all(
                    e["kind"] in {"analyzer", "tool_dependency"} and e["state"] == "missing"
                    for e in problems)):
            return reason
        raise ValueError(reason)
    if status or data.get("project") != project or rows.keys() != set(scans):
        raise ValueError("inconsistent OSA-K probe status or selection")
    for name, row in rows.items():
        require_observation(name, row)
        if supplied and (row["deferred"] or row.get("operations") != []):
            raise ValueError(f"{name}: unresolved compiler dependencies after export")
        if ("plan" in inventory
                and row.get("operations") != inventory["plan"]["checks"][name]["operations"]):
            raise ValueError(f"{name}: probe operations differ from plan")
    return None


def checkpatch_skip(kit, root, project, config_dir, *, optional, env=None):
    cmd = project_command(kit.cli, "probe", root, project, ["checkpatch"], config_dir)
    proc = sp.run([*cmd, "--format", "json"], cwd=root, env=env, capture_output=True, timeout=60)
    if not proc.stdout:
        raise ValueError(proc.stderr.decode(errors="replace").strip() or "missing Checkpatch probe")
    return verify_probe(json.loads(proc.stdout), {"checkpatch"}, {"project": project},
                        proc.returncode, optional=optional)


def names_valid(values):
    return (isinstance(values, list) and all(isinstance(s, str) and s for s in values)
            and len(values) == len(set(values)))


def capabilities(data, project):
    """Check fields the scheduler uses, including names used as stage paths."""
    project_response(data, project)
    names, specs = data.get("analyzers"), data.get("capabilities")
    if (type(data.get("config_version")) is not int or data["config_version"] != 1
            or not names or not names_valid(names) or not isinstance(specs, dict)
            or set(names) != specs.keys() or not isinstance(data.get("targets"), dict)
            or not names_valid(data.get("compile_scopes"))):
        raise ValueError("invalid OSA-K analyzer inventory")
    for name, spec in specs.items():
        if (not re.fullmatch("[a-z][a-z0-9_-]*", name) or not isinstance(spec, dict)
                or not names_valid(spec.get("selectors"))
                or not isinstance(spec.get("requirements"), dict)):
            raise ValueError(f"{name}: invalid OSA-K capabilities")
        override = spec["requirements"].get("override")
        if override is not None and not isinstance(override, str):
            raise ValueError(f"{name}: invalid environment override")
    return specs
