import hashlib
import json
from functools import cache

from integrations.osa_k import reports as kit_reports

from . import kunit, kunit_result
from .bundle import runtime_files
from .timing import timing_lines


def stage_artifacts(row):
    yield from row.get("reports", [])
    if row.get("log"):
        yield row["log"]


def successful_execution(row):
    return (all(type(row.get(k)) is int and row[k] == 0 for k in ("exit_code", "warnings"))
            and row.get("reason", "") == "")


def stage_passed(row):
    return (row["state"] == "PASS" and successful_execution(row)
            and not row.get("evidence_lost") and not row.get("missing_artifacts"))


SCHEMA = 14


@cache
def runtime_digest(drivers):
    """Include the OSA-K integration for full scans and Checkpatch diffs."""
    digest = hashlib.sha256()
    for path, data in sorted(runtime_files().items()):
        if (not drivers and path.startswith("integrations/osa_k/")
                and path != "integrations/osa_k/cli.py"):
            continue
        digest.update(path.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def runner_digest(project):
    drivers = project.checks.plan(project.name).needs_drivers(None)
    policy = [runtime_digest(drivers), project.adapter.digest, project.name, project.check,
              project.required_files, project.required_submodules, project.private_paths]
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def verdict(rows, issues):
    # Dependency skips after a confirmed build failure belong to that failure.
    allowed = {"PASS", "FAIL"}
    if any(row["state"] == "FAIL" for row in rows):
        allowed.add("BLOCKED")
    if issues or not rows or any(
        row["state"] not in allowed or row.get("evidence_lost")
        or (row["state"] == "PASS" and not successful_execution(row))
        or row.get("missing_artifacts") for row in rows
    ):
        return "INCOMPLETE"
    return "PASS" if all(map(stage_passed, rows)) else "FAIL"


def input_id(manifest):
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def outcome(run, stages, scope, issues):
    """Derive the public verdicts and typed errors from one completed plan."""
    if not run.matches(stages):
        issues = [*issues, "stage inventory mismatch"]
    errors = [dict(kind="infrastructure", message=message) for message in issues]
    for row in stages:
        if not stage_passed(row):
            kind = "evidence" if row.get("evidence_lost") else "stage"
            errors.append(dict(kind=kind, stage=row["name"]))
    components = {}
    if scope != "selected":
        for component in sorted(run.coverage.required(scope)):
            rows = run.rows(stages, {component})
            if not rows and not issues:
                raise ValueError(f"no stages planned for {component}")
            components[component] = verdict(rows, issues)
    return dict(components=components, errors=errors, state=verdict(stages, issues))


def result_issues(report):
    errors = report.get("errors")
    if not isinstance(errors, list) or not all(isinstance(e, dict) for e in errors):
        raise ValueError("invalid report errors")
    return [e.get("message") for e in errors if e.get("kind") == "infrastructure"]


def analyzer_details(row):
    timing = row.get("osa_k_timing")
    if not timing:
        return
    counts = row["occurrences"]
    if counts["total"]:
        yield (f"  Occurrences: {counts['total']} total, {counts['active']} active, "
               f"{counts['suppressed']} suppressed")
    for label in ("invocation", "analyzer"):
        phases = timing[label]
        durations = [(p["wall_seconds"], name) for name, p in phases.items()
                     if isinstance(p, dict) and p.get("wall_seconds", 0) >= 0.01]
        if durations:
            yield f"  {label} phases (overlap): " + ", ".join(
                f"{name} {wall:.2f}s" for wall, name in sorted(durations, reverse=True)[:4])
    analyzer = timing["analyzer"]
    workers = analyzer.get("workers", {})
    if workers.get("wall_seconds") and "slot_seconds" in workers:
        slots = workers["slot_seconds"] / workers["wall_seconds"]
        yield f"  Occupied slots: {slots:.1f}/{workers['jobs']} across {workers['tasks']} tasks"
    for item in timing["slowest_operations"]:
        yield f"  {item['name']}: {item['wall_seconds']:.2f}s"


def overview(out, report):
    manifest = json.loads((out / "input.json").read_text())
    rows = report["stages"]
    passed = sum(stage_passed(row) for row in rows)
    source = manifest.get("ref") or "worktree"
    scope = report.get("scope", "full")
    lines = [
        f"{report['state']}   {scope} run   {passed}/{len(rows)} stages passed",
        f"{report.get('target', manifest.get('target', ''))}   {report.get('kernel', '')}   "
        f"{source} at {manifest['head']}",
        f"Snapshot {manifest['snapshot']}   elapsed {report.get('seconds', 'unknown')}s",
        "",
    ]
    lines.extend(
        f"Unavailable {host}: {reason}" for host, reason in report.get("unavailable", {}).items()
    )
    lines.extend(result_issues(report))
    parts = {step["name"]: step["component"] for step in manifest.get("plan", [])}
    last = None
    order = {"lint": 0, "build": 1, "test": 2}
    for row in sorted(rows, key=lambda row: order.get(parts.get(row["name"]), 0)):
        name = row["name"]
        if parts.get(name) != last:
            last = parts[name]
            lines.append(f"\n{last.upper()}  {report.get('components', {}).get(last, '')}")
        duration = f"{row['seconds']:.1f}s" if "seconds" in row else "-"
        detail = []
        if (wait := row.get("memory_wait_seconds")) is not None and wait >= 1:
            detail.append(f"{wait:.1f}s waiting for RAM")
        if row.get("warnings") or (name in {kunit.BUILD, "analyzer-build"} and "warnings" in row):
            detail.append(f"{row['warnings']} build warnings")
        if isinstance(row.get("result"), dict) and row["result"].get("tests"):
            detail.append(f"{row['result']['tests']} tests")
        if row.get("host"):
            detail.append(row["host"])
        if row.get("reason"):
            detail.append(row["reason"])
        if row.get("missing_artifacts"):
            detail.append("missing artifacts: " + ", ".join(row["missing_artifacts"]))
        state = row["state"]
        if state == "PASS" and not stage_passed(row):
            state = "INCOMPLETE"
            if not successful_execution(row):
                detail.append(f"unconfirmed success (exit {row.get('exit_code')})")
        lines.append(f"{state:9} {name:22} {duration:>8}  {' | '.join(detail)}".rstrip())
        for check in row.get("checks", []):
            status = "FAIL" if check["exit_code"] else "PASS"
            lines.append(f"  {status:7} {check['name']:22} {check['seconds']:.2f}s")
        lines.extend(kunit_result.details(row))
        lines.extend(analyzer_details(row))
        if not stage_passed(row):
            paths = [
                *sorted((out / name).glob("result.json")),
                *sorted((out / name).glob(kit_reports.ARCHIVE)),
                *sorted((out / name).glob("invocation")),
                *sorted((out / name).glob("compiler-probe.json")),
                *sorted((out / name).glob("*/report.txt")),
            ]
            if row.get("log") and (out / row["log"]).is_file():
                console = out / row["log"]
                paths.append(console)
                if name == kunit.RUN and not row.get("kunit"):
                    lines.extend("  " + line for line in kunit_result.guest_crash(console))
            lines.extend(f"  {path.relative_to(out)}" for path in paths)
            lines.extend("  " + line for line in row.get("examples", [])[:3])
    lines.extend(timing_lines(report))
    (out / "report.txt").write_text("\n".join(lines) + "\n")
    return lines[0]
