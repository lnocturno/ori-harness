"""Evaluate the requested scope against saved reports for one committed snapshot."""

import hashlib
import json
import os
import re
from pathlib import Path

from integrations.osa_k import discovery
from integrations.osa_k import reports as kit_reports

from . import analyzers, kunit
from .commands import build_warnings
from .common import git, read_object
from .plan import Executor
from .project import assignment_key
from .report import (
    SCHEMA,
    input_id,
    outcome,
    result_issues,
    runner_digest,
    stage_artifacts,
    stage_passed,
    verdict,
)
from .rewrites import report_heads


def report_root(osak):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / ("ori-osak" if osak else "ori-check")


def report_directory(project, head):
    return report_root(project.osak_only) / project.name / head


def same_run_settings(reference, manifest):
    """Match requests even when a newer attempt could not acquire a worker."""
    return (all(reference[k] == manifest[k] for k in ("profile", "configured_hosts"))
            and all(reference["options"][k] == manifest["options"][k]
                    for k in ("timeout", "parallel")))


def same_execution(reference, manifest):
    return same_run_settings(reference, manifest) and all(
        reference.get(key) and reference[key] == manifest.get(key)
        for key in ("target", "environment")
    )


def damaged_report_start(folder, heads, profile, required, project):
    """A surviving summary can disqualify an older PASS, never certify one."""
    path = folder / "summary.json"
    try:
        summary = read_object(path)
    except (OSError, ValueError):
        return None
    if summary.get("schema") != SCHEMA or summary.get("project") != project.name:
        return None  # Earlier producers cannot order current runs.
    head = summary.get("head")
    if not isinstance(head, str) or head not in heads or summary.get("snapshot") != head:
        return None
    if profile and summary.get("profile") not in (None, profile):
        return None
    coverage = project.checks.coverage
    scope = summary.get("scope")
    if scope in coverage.components and scope not in coverage.required(required):
        return None
    started = summary.get("started_at_ns")
    return started if type(started) is int and started > 0 else float("inf")


def validate_manifest(manifest, project):
    """Distinguish a damaged selection from a valid run on a different input."""
    options = manifest.get("options")
    changes = manifest.get("working_changes")
    if (manifest.get("project") != project.name
            or manifest.get("binding") != assignment_key(project)):
        raise ValueError(f"expected a check report for {project.name}")
    if manifest.get("schema") != SCHEMA or manifest.get("transport") != "rsync":
        raise ValueError("invalid or unsupported check schema")
    if (not all(isinstance(manifest.get(k), str)
                and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", manifest[k])
                for k in ("head", "snapshot", "tree", *project.checks.gitlinks))
            or not isinstance(changes, list) or not all(isinstance(c, str) for c in changes)
            or bool(changes) != (manifest["head"] != manifest["snapshot"])
            or not isinstance(manifest.get("profile"), str) or not manifest["profile"].strip()
            or not isinstance(options, dict) or "only" not in options):
        raise ValueError("incomplete check manifest")
    started = manifest.get("started_at_ns")
    if type(started) is not int or started <= 0:
        raise ValueError("missing report start time")
    hosts = manifest.get("configured_hosts")
    if not isinstance(hosts, list) or not hosts:
        raise ValueError("missing configured hosts")
    for host in hosts:
        if (not isinstance(host, dict) or not isinstance(host.get("target"), str)
                or not host["target"] or "image" not in host):
            raise ValueError("invalid configured host")
        image = host["image"]
        if image is not None and (not isinstance(image, str) or not image.strip()):
            raise ValueError("invalid host image")
        if "image_size" in host or "image_mtime_ns" in host:
            if (image is None or type(host.get("image_size")) is not int
                    or host["image_size"] < 0 or type(host.get("image_mtime_ns")) is not int):
                raise ValueError("invalid host image metadata")
        for key in ("cpus", "ram_gib", "guest_cpus", "memory"):
            if key in host and host[key] is None:
                continue
            if type(host.get(key)) is not int or host[key] <= 0:
                raise ValueError(f"invalid host {key}")
    for key in ("parallel", "timeout"):
        if type(options.get(key)) is not int or options[key] <= 0:
            raise ValueError(f"invalid check {key}")
    only = options["only"]
    if only is not None and not (
        isinstance(only, list) and only and all(
            isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) for name in only
        )
    ):
        raise ValueError("invalid check selection")


def matching_scope(manifest, heads, profile, required, project, selection):
    validate_manifest(manifest, project)
    checked = manifest["head"]
    only = manifest["options"]["only"]
    if (
        manifest["working_changes"] != []
        or checked not in heads or manifest["snapshot"] != checked
        or (heads[checked] and not project.osak_only and manifest.get("base") != heads[checked])
        or (selection and only and set(selection).isdisjoint(only))
        or (profile and manifest.get("profile") != profile)
    ):
        return None
    coverage = project.checks.coverage
    scope = coverage.scope(only)
    wanted = coverage.required(required)
    if scope == "selected":
        # A pending run has no summary yet. Resolve its component ownership
        # from the pinned selection before asking for completion evidence.
        planner = project.checks.plan(project.name, manifest.get("osa_k_project"))
        available = {job.component for job in planner.resolve(only).jobs}
    else:
        available = coverage.required(scope)
    if not wanted.intersection(available):
        return None
    return scope


def verify_selection(manifest, summary, project):
    """Cross-check duplicated fields before a filter can discard a newer run."""
    if (summary.get("schema") != SCHEMA or input_id(manifest) != summary.get("input_sha256")
            or summary.get("project") != manifest.get("project")
            or not {"head", "snapshot", "started_at_ns", "profile"} <= summary.keys()):
        raise ValueError("result is not bound to the check manifest")
    for key in ("head", "snapshot", "tree", "profile", "transport", "started_at_ns",
                "options", "configured_hosts", *project.checks.gitlinks):
        if key in summary and summary[key] != manifest.get(key):
            raise ValueError(f"report {key} differs from the check manifest")
    if summary.get("kernel") != manifest.get("kernel"):
        raise ValueError("report kernel differs from the assigned worker")
    if "target" in summary and summary["target"] != manifest.get("target", ""):
        raise ValueError("report target differs from the assigned worker")
    options = manifest["options"]
    label = project.checks.coverage.scope(options["only"])
    if summary.get("scope") != label:
        raise ValueError("report scope differs from the requested plan")


def verify_stage(folder, stage, manifest, project, run, drivers, verified):
    snapshot = manifest["snapshot"]
    name = stage["name"]
    if stage.get("evidence_lost") or any(
        not (folder / path).is_file() for path in stage_artifacts(stage)
    ):
        raise ValueError(f"missing artifacts for {name}")
    status = stage.get("exit_code")
    warnings = 0
    cmd = project.checks.commands.get(name)
    executor = run.steps[name].executor
    verify_build = project.checks.kunit.verify_build if executor == Executor.MODULE else None
    if verify_build:
        warnings = build_warnings(folder / name / "console.log")
        if type(stage.get("warnings")) is not int or stage["warnings"] != warnings:
            raise ValueError(f"{name}: inconsistent build warnings")
    if type(status) is not int or (stage["state"] == "FAIL" and not (status or warnings)):
        raise ValueError(f"{name}: inconsistent stage exit status")
    if executor == Executor.LINT:
        from .lint import verified_checks
        if stage["checks"] != verified_checks(folder / name, status, manifest, project):
            raise ValueError("lint checks differ from the worker report")
    elif verify_build:
        verify_build(folder / name, manifest, status, stage)
    elif executor == Executor.COMMAND:
        result = cmd.result(folder / name, status, snapshot)
        # A JSON boolean cannot stand in for a count of one.
        if (stage.get("command") != cmd.argv
                or (cmd.component == "build" and result["warnings"] != stage["warnings"])
                or json.dumps(stage.get("result"), sort_keys=True)
                != json.dumps(result, sort_keys=True)):
            raise ValueError(f"{name}: project command or result differs from the report")
    elif executor == Executor.GUEST:
        project.checks.kunit.verify(folder / name, manifest, status, fields=stage)
    elif name in run.scans:
        discovery.require_observation(name, manifest["observations"][name])
        if run.database_for(name):
            probe = read_object(folder / name / "compiler-probe.json")
            digest = analyzers.checked_observation(probe, name, project.name)
            if digest != stage.get("compiler_observation"):
                raise ValueError(f"{name}: compiler observation mismatch")
        with (folder / name / kit_reports.ARCHIVE).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != stage.get("archive_sha256"):
                raise ValueError(f"{name}: OSA-K archive checksum mismatch")
        report = analyzers.verify_native_report(
            project, name, folder / name, manifest, drivers=drivers.repo,
            database_stage=run.database_for(name), verified=verified, status=status,
        )
        if report["invocation_id"] != stage.get("invocation_id"):
            raise ValueError(f"{name}: invocation belongs to a different attempt")
        counts = report["diagnostics"]["occurrences"]
        if status == 0 and (report["findings"] or counts["active"]):
            raise ValueError(f"{name}: active diagnostics in a passing report")
        if "occurrences" in stage and stage["occurrences"] != counts:
            raise ValueError(f"{name}: inconsistent diagnostic counts")


def verified_failure(project, run, stage):
    if stage["state"] != "FAIL":
        return False
    executor = run.steps[stage["name"]].executor
    if executor == Executor.MODULE:
        return project.checks.kunit.verify_build is not None
    return executor in {Executor.LINT, Executor.COMMAND, Executor.SCAN, Executor.GUEST}


def verify_artifacts(repo, folder, selected, manifest, project, run, *, drivers, collecting=False):
    names = {row["name"] for row in selected}
    scans = run.scans & names
    if scans:
        if not drivers or manifest.get("osa_k") != drivers.commit:
            raise ValueError("evidence belongs to a different driver revision")
    if scans:
        inventory = manifest["osa_k_project"]
        discovery.validate_plan(inventory["plan"], inventory, run.scans)
    verified = set()
    for stage in selected:
        if collecting and not (stage_passed(stage) or verified_failure(project, run, stage)):
            continue
        try:
            verify_stage(folder, stage, manifest, project, run, drivers, verified)
        except (OSError, ValueError, TypeError, KeyError) as err:
            if not collecting:
                raise
            stage.update(state="INCOMPLETE", evidence_lost=True, reason=f"invalid evidence: {err}")


def validate_receipt(repo, folder, manifest, summary, project):
    """Apply one coverage and verdict contract to newly collected and saved reports."""
    options = manifest["options"]
    verify_selection(manifest, summary, project)
    expected = summary.get("expected")
    if not isinstance(expected, list):
        raise ValueError("missing stage inventory")
    planner = project.checks.plan(project.name, manifest.get("osa_k_project"))
    if not project.osak_only and not re.fullmatch(r"[a-f0-9]{40,64}", manifest.get("base", "")):
        raise ValueError("ori-check requires a series base")
    run = planner.resolve(options["only"])
    stages = summary.get("stages")
    if (manifest.get("plan") != run.describe() or not run.matches(stages)
            or sorted(expected) != sorted(run.stages)):
        raise ValueError("reported inventory differs from the pinned plan")
    target = manifest.get("target")
    if (any(row.get("host") != target for row in stages)
            or (not target and any(row["state"] in {"PASS", "FAIL"} for row in stages))):
        raise ValueError("stage host differs from the assigned worker")
    kunit.validate_backend(run.tasks, options)
    if run.guest and summary.get("target") and not any(
        h["target"] == summary["target"] and h["guest_cpus"] and h["memory"]
        for h in manifest["configured_hosts"]
    ):
        raise ValueError("missing KUnit host limits")
    issues = result_issues(summary)
    if summary.get("state") not in {"PASS", "FAIL", "INCOMPLETE"} or not isinstance(issues, list):
        raise ValueError("missing final report state")
    states = {"PASS", "FAIL", "ERROR", "BLOCKED", "CANCELLED", "INCOMPLETE"}
    if any(row.get("state") not in states for row in stages) or not all(
        isinstance(issue, str) for issue in issues
    ):
        raise ValueError("invalid stage status or issue in report")
    if (folder / "harness-error.json").exists():
        raise ValueError("ori-check recorded a harness error")

    calculated = outcome(run, stages, summary["scope"], issues)
    if "issues" in summary or any(summary.get(k) != v for k, v in calculated.items()):
        raise ValueError("structured result contradicts the recorded stages")
    return run, stages, issues


def verify_collected(repo, folder, summary, *, project, drivers=None):
    """Validate transported evidence before publishing the first local verdict."""
    manifest = read_object(folder / "input.json")
    validate_manifest(manifest, project)
    run, stages, _ = validate_receipt(repo, folder, manifest, summary, project)
    verify_artifacts(repo, folder, stages, manifest, project, run, drivers=drivers,
                     collecting=True)


def stored_result(repo, folder, manifest, head, required, *, project, drivers, failure_only):
    checked = manifest["head"]
    tree = git(repo, "rev-parse", checked + "^{tree}").decode().strip()
    identity = (checked, checked, tree)
    summary = read_object(folder / "summary.json")
    if tuple(manifest[k] for k in ("head", "snapshot", "tree")) != identity:
        raise ValueError("report does not describe the expected committed tree")
    run, stages, issues = validate_receipt(repo, folder, manifest, summary, project)
    selected = stages
    failures = [s for s in selected if not stage_passed(s)]
    if failure_only and not (failures or issues):
        return None
    status = verdict(selected, issues)
    if status == "PASS":
        for key, path in project.checks.gitlinks.items():
            pinned = git(repo, "rev-parse", f"{checked}:{path}").decode().strip()
            if manifest[key] != pinned:
                raise ValueError(f"report does not describe the committed {path} revision")
        verify_artifacts(repo, folder, selected, manifest, project, run, drivers=drivers)
    elif status == "FAIL":
        failed = {row["name"] for row in failures if verified_failure(project, run, row)}
        if failed:
            # A failed consumer depends on the same build evidence as a passing one.
            required_stages = failed | {dep for name, dep in run.dependencies.items()
                                        if name in failed}
            evidence = [row for row in selected if row["name"] in required_stages]
            verify_artifacts(repo, folder, evidence, manifest, project, run, drivers=drivers)
    result = dict(
        status=status,
        scope=required,
        report_scope=summary["scope"],
        head=head,
        checked_head=checked,
        tree=tree,
        report=str(folder.resolve()),
    )
    if status != "PASS":
        result.update(failed_stages=[s["name"] for s in failures], issues=issues)
    return result


def lookup(
    repo, parent, head, required, *, project, profile=None, folder=None,
    compatible=None, additional_parent=None, base=None, only=None,
):
    """Use one full report for full PASS; a newer component failure supersedes it."""
    policy = project.checks
    wanted = policy.coverage.required(required)
    heads = report_heads(repo, project, head, base)
    roots = {parent.resolve()}
    roots.update(report_directory(project, old).resolve() for old in heads if old != head)
    if additional_parent is not None:
        roots.add(additional_parent.resolve())
    paths = ([folder / "input.json"] if folder is not None else
             (run / "input.json" for root in roots for run in root.glob("*/")))
    candidates = []
    for path in paths:
        match = None
        try:
            manifest = read_object(path)
            match = matching_scope(manifest, heads, profile, required, project, only)
            started = manifest["started_at_ns"]
            summary_path = path.with_name("summary.json")
            if summary_path.is_file():
                verify_selection(manifest, read_object(summary_path), project)
        except (OSError, ValueError):
            if folder is not None:
                raise
            # Either record may be the damaged one. Respect both possible
            # start times and scopes, without treating either as proof of PASS.
            fallback = damaged_report_start(path.parent, heads, profile, required, project)
            if match or fallback is not None:
                latest = max(started if match else 0, fallback or 0)
                candidates.append((latest, path, None))
            continue
        if match:
            candidates.append((started, path, manifest))

    drivers = None
    if candidates and policy.plan(project.name).needs_drivers(sorted(wanted)):
        drivers = analyzers.analyzer_source()
    for _, path, manifest in sorted(candidates, reverse=True):
        if manifest is None:
            raise ValueError(f"{path}: cannot verify a potentially matching run")
        if compatible and not compatible(path.parent, manifest):
            continue
        if manifest.get("execution_sha256") != runner_digest(project):
            return None
        selection = manifest["options"]["only"]
        if (drivers and policy.plan(project.name).needs_drivers(selection)
                and manifest.get("osa_k") != drivers.commit):
            return None
        # A partial scan can veto a full PASS, never supply it. A named selection
        # can only use a PASS covering that exact set of analyzers.
        failure_only = set(selection or ()) != set(only or ())
        if failure_only and folder is not None:
            continue
        result = stored_result(repo, path.parent, manifest, head, required,
                               project=project, drivers=drivers, failure_only=failure_only)
        if result is None:
            continue
        if only and failure_only:
            return None
        if result["checked_head"] != head:
            if result["status"] != "PASS":
                return None
            result["base"] = heads[result["checked_head"]]
        if only:
            result.update(scope="selected", only=only)
        return result
    return None
