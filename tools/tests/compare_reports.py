import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from ori_check import analyzers  # noqa: E402
from ori_check.project import bound_project  # noqa: E402
from ori_check.report import result_issues  # noqa: E402

from integrations import osa_k  # noqa: E402
from integrations.osa_k import reports as kit_reports  # noqa: E402


def read(path):
    return json.loads(path.read_bytes())


def inventory(d):
    inp = read(d / "input.json")
    assignment = read(d / "assignment.json")
    result = {}

    def norm(s):
        return s.replace(assignment["remote"], "$RUN")

    def add(k, x):
        if not isinstance(x, bytes):
            x = norm(json.dumps(x, sort_keys=True, ensure_ascii=False)).encode()
        result[k] = hashlib.sha256(x).hexdigest()

    summary = read(d / "summary.json")
    rows = summary["stages"]
    stages = {s["name"] for s in rows}
    error = d / "harness-error.json"
    add("run.state", summary["state"])
    issues = result_issues(summary)
    add("run.issues", sorted(norm(issue) for issue in issues))
    add("run.harness_error", read(error)["reason"] if error.exists() else None)
    add("stage_status", {row["name"]: row["state"] for row in rows})
    add("stage_evidence", {
        row["name"]: sorted(row.get("missing_artifacts", []))
        for row in rows if row.get("evidence_lost")
    })
    add("source", {k: inp.get(k) for k in ("project", "snapshot", "head", "tree",
                                            "osa_k", "working_changes")})
    add("stages", sorted(stages))
    add("build.warnings", {t["name"]: t["warnings"] for t in rows if t["name"].endswith("-build")})
    native_checks(d, add, rows, inp)
    return result


def kunit_case(line):
    match = re.match(r"^(\s*)(not ok|ok) (\d+) (.*?)(?:\s*#\s*(.*))?$", line)
    if match:
        indent, status, number, name, directive = match.groups()
        # A skip looks like a success in KTAP. Ignore unrelated comments such as timings.
        if directive and re.match(r"SKIP\b", directive):
            status += " # " + directive
        return len(indent), status, number, name


def native_checks(d, add, rows, inp):
    for build in ("kunit-build", "analyzer-build"):
        database = d / build / "compile_commands.json"
        if database.exists():
            add("build.commands", read(database))
            add("build.command_targets", read(database.with_name("export.json"))["command_targets"])
    if "osa_k_project" in inp:
        kit = osa_k.pinned()
        project = bound_project(Path.cwd(), inp["snapshot"]).for_osak()
        if project.name != inp["project"]:
            raise ValueError("run the comparison from the bound project checkout")
        planner = project.checks.plan(project.name, inp["osa_k_project"])
        plan = planner.resolve(inp["options"]["only"])
        verified = set()
        for row in rows:
            tool = row["name"]
            if tool not in plan.scans:
                continue
            run = analyzers.verify_native_report(
                project, tool, d / tool, inp, drivers=kit.root, status=row["exit_code"],
                database_stage=plan.database_for(tool), verified=verified,
            )
            add(tool + ".outcome", run["outcome"])
            add(tool + ".coverage", run["coverage"])
            add(tool + ".observation", inp["observations"][tool])
    for row in rows:
        if "result" in row:
            add(row["name"] + ".result", row["result"])
        if row["name"] == "kunit-run":
            compare_guest(d, row, add)


def compare_guest(directory, stage, add):
    """Compare the verified stage summary and KTAP, independent of native result formats."""
    if stage["state"] not in ("PASS", "FAIL"):
        return
    summary = stage.get("kunit")
    if not summary or not summary.get("suite_count") or not summary.get("counts"):
        raise ValueError("missing KUnit summary")
    for key in ("status", "kernel_status", "module_state", "counts", "suite_count", "diagnostics"):
        add("kunit." + key, summary.get(key))
    files = sorted((directory / "kunit-run").glob("*/ktap/*.ktap"))
    recorded = {p for p in stage["reports"] if p.endswith(".ktap")}
    if (len(files) != summary["suite_count"] or len({p.name for p in files}) != len(files)
            or {str(p.relative_to(directory)) for p in files} != recorded):
        raise ValueError("KUnit suite inventory differs from the collected reports")

    cases = {}
    assertions = {}
    for path in files:
        rows = cases[path.name] = []
        block = None
        for line in path.read_text().splitlines():
            text = line.strip()
            if row := kunit_case(line):
                rows.append(row)
                block = None
            elif text.startswith("#"):
                block = None
                if re.search(r"\b(?:EXPECTATION|ASSERTION) FAILED\b", text):
                    block = [text]
                    assertions.setdefault(path.name, []).append(block)
            elif block is not None and text:
                block.append(text)
        if not rows or rows[-1][0] != 0:
            raise ValueError(f"{path}: missing top-level KTAP result")
    add(
        "kunit.inventory",
        {p: [(i, n, name) for i, state, n, name in rows] for p, rows in cases.items()},
    )
    add("kunit.statuses", cases)
    add("kunit.assertions", assertions)


def audits(base, new):
    """Use OSA-K's resolved selection, input identities and diagnostic fingerprints."""
    def reports(root):
        return {p.parent.name: p for p in root.glob("*/" + kit_reports.ARCHIVE)}

    previous, current = reports(base), reports(new)
    if previous.keys() != current.keys():
        raise ValueError("different native report inventories")
    if not current:
        return {}
    kit = osa_k.pinned()
    project = read(new / "input.json")["project"]
    return {tool: kit_reports.audit(kit.root, project, tool, directory, baseline=previous[tool])
            for tool, directory in sorted(current.items())}


def compare(base, new):
    a, b = inventory(base), inventory(new)
    diff = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
    reports = audits(base, new)
    for tool, audit in reports.items():
        changes = audit["comparison"]
        if changes["differences"] or changes["changes"] or any(changes["native_delta"].values()):
            diff.append(tool + ".audit")
        skipped = changes.get("skipped_rules")
        if skipped and (skipped["added"] or skipped["removed"]):
            diff.append(tool + ".skipped_rules")
        limits = changes.get("coverage_limits")
        if limits is not None and (not limits["comparable"] or limits["added"]
                                   or limits["removed"] or limits["changed"]):
            diff.append(tool + ".coverage_limits")
    r = dict(
        audits=reports,
        baseline=str(base),
        tested=str(new),
        different=diff,
        checks={k: dict(baseline=a.get(k), actual=b.get(k)) for k in sorted(a.keys() | b.keys())},
    )
    (new / "equivalence.json").write_text(json.dumps(r, indent=2) + "\n")
    print(len(a), "comparisons; differing:", diff)
    return bool(diff)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Compare verdicts, infrastructure issues, coverage, tools and diagnostics."
    )
    parser.add_argument("baseline", type=Path)
    parser.add_argument("tested", type=Path)
    args = parser.parse_args()
    sys.exit(compare(args.baseline, args.tested))
