"""Read the public report archive, verification, findings and audit contracts."""

import re

from .cli import build_args, project_response, verified, version_check

ARCHIVE = "invocation.tar.zst"


def pack(drivers, stage):
    archive = stage / ARCHIVE
    record = verified([str(drivers / "osa-k"), "report", "pack", "--run", str(stage / "invocation"),
                       "--output", str(archive)])
    version_check(record)
    if (record.get("archive") != str(archive) or record.get("bytes") != archive.stat().st_size
            or not re.fullmatch("[0-9a-f]{64}", str(record.get("sha256")))):
        raise ValueError("invalid OSA-K archive receipt")
    return record["sha256"]


def rejection(record):
    version_check(record)
    state = record.get("state")
    if (state not in ("incomplete", "interrupted", "invalid", "expectation_failed")
            or not isinstance(record.get("message"), str)
            or not isinstance(record.get("failures"), list)):
        raise ValueError("invalid OSA-K verification rejection")
    messages = [f"{state}: {record['message']}"]
    for row in record["failures"][:3]:
        fields = ("profile", "batch", "input", "native_status", "log")
        detail = " ".join(f"{key}={row[key]}" for key in fields if key in row)
        if not detail and row["message"] in record["message"]:
            continue
        messages.append(f"{row['analyzer']} {row['code']}: {row['message']} {detail}".rstrip())
    return "; ".join(messages)


def examples(diagnostics):
    """Format the active locations selected by the verifier."""
    for row in diagnostics["examples"]:
        location = row["file"] or row["external_file"]
        if location and row["line"] is not None:
            location += f":{row['line']}"
            if row["column"] is not None:
                location += f":{row['column']}"
        label = " ".join(filter(None, (location, row["severity"], row["rule"])))
        if row["active_occurrences"] > 1:
            label += f" ({row['active_occurrences']} active)"
        yield f"{label}: {row['message']}"


def verify_report(drivers, directory, name, manifest, *, status=0, database=None, export=None,
                  build=None):
    """Check a full invocation using the observed exit code and original worker paths."""
    require = ["--require-clean-worktrees", "--require-full", "--require-coverage",
               "--examples", "3"]
    if database is not None:
        require.extend(["--expect-database", str(database), "--compile-manifest", str(export)])
        require.extend(build_args(build))
    return _verify(drivers, directory, name, manifest, status, require,
                   scope=manifest["osa_k_project"]["plan"]["export_scope"] if database else None)


def verify_diff(drivers, directory, project, manifest, status):
    """Only OSA-K can certify a skipped diff has an empty source selection."""
    return _verify(drivers, directory, "checkpatch", dict(manifest, project=project), status,
                   ["--mode", "diff", "--base", manifest["base"], "--require-clean-worktrees",
                    "--examples", "3"])


def _verify(drivers, directory, name, manifest, status, require, *, scope=None):
    cmd = [str(drivers / "osa-k"), "report", "verify", "--run", str(directory),
           "--analyzer", name, "--project", manifest["project"],
           "--commit", manifest["snapshot"], "--kit-commit", manifest["osa_k"],
           "--expect-status", str(status), *require]
    result = verified(cmd, status=status, rejection=rejection)
    compilation = result["compilation"]
    if scope is None:
        if compilation is not None:
            raise ValueError(f"{name}: unexpected compilation export")
    elif not isinstance(compilation, dict) or compilation.get("scope") != scope:
        raise ValueError(f"{name}: missing or unexpected compilation scope")
    index, runs = result["index"], result["runs"]
    project_response(index, manifest["project"])
    if set(runs) != {name} or type(index["status"]) is not int or index["status"] != status:
        raise ValueError(f"{name}: unexpected OSA-K invocation")
    run = runs[name]
    project_response(run, manifest["project"])
    if run["analyzer"] != name:
        raise ValueError(f"{name}: unexpected analyzer summary")
    if not run.get("invocation_id") or run["invocation_id"] != index["invocation_id"]:
        raise ValueError(f"{name}: missing or mismatched invocation ID")
    return dict(run, invocation_timing=index["timing"])


def audit(drivers, project, analyzer, directory, *, baseline=None, env=None):
    """Ask the pinned CLI for informational policy diagnostics, never a verdict."""
    cmd = [str(drivers / "osa-k"), "policy", "audit", analyzer, "--run", str(directory)]
    if baseline:
        cmd.extend(["--baseline", str(baseline)])
    report = verified(cmd, env=env)
    project_response(report, project)
    if (report.get("analyzer") != analyzer
            or (baseline and not isinstance(report.get("comparison"), dict))):
        raise ValueError(f"{analyzer}: unexpected audit response")
    return report
