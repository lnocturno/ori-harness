"""Plan and record the reviewer results for one pinned review assignment."""

import os
import subprocess

from ori.mr.model import model_ids
from ori.mr.review import plan as review_plan

RESOLVABLE = ("fixed", "withdrawn")
FINDING_SUMMARY = ("location", "cause", "trigger", "effect")


def assignments(action, scope, version, previous, repo, *, thread_ids, changes):
    if action not in {"full_review", "incremental_review"}:
        raise ValueError("discussion follow-up has no reviewer passes")
    discussions = ["threads"] if thread_ids else []
    if scope == "empty":
        base = version["base"]
        if action == "incremental_review":
            if previous["base"] != base:
                raise ValueError("a rebase requires standard incremental review")
            base = previous["head"]

        # Compare pinned trees; caller branch and local edits are irrelevant.
        def tree(commit):
            return subprocess.check_output(
                ["git", "-C", repo, "rev-parse", "--verify", "--end-of-options", commit + "^{tree}"]
            )

        if tree(base) != tree(version["head"]):
            raise ValueError("the pinned commits do not have an empty diff")
        return discussions
    if action == "incremental_review" and scope == "standard":
        return [*discussions, "series"]
    if action == "full_review" and scope in {"standard", "kernel"}:
        documentation_only = bool(changes) and all(
            old.endswith(".md") and new.endswith(".md") for old, new in changes
        )
        roles = ["tests"] if documentation_only else ["code", "tests"]
        if scope == "kernel" and not documentation_only:
            roles.append("kernel")
        return [*roles, *discussions, "series"]
    raise ValueError("invalid scope for this review action")


def changed_files(repo, base, head):
    """Return (old, new) paths; a rename carries its old review gap to the new name."""
    data = subprocess.check_output([
        "git", "-C", repo, "diff", "--no-relative", "--name-status", "-z", "--find-renames",
        "--ignore-submodules=none", "--end-of-options", base, head, "--",
    ])
    fields = iter(os.fsdecode(value) for value in data.split(b"\0") if value)
    changes = []
    for status in fields:
        path = next(fields)
        new = next(fields) if status.startswith(("R", "C")) else path
        changes.append((path if not status.startswith("C") else new, new))
    return changes


def changed_paths(repo, base, head):
    return [new for _, new in changed_files(repo, base, head)]


def require_inventory(passes):
    if not passes or not isinstance(passes.get("paths"), list):
        raise ValueError("review requires a path inventory")
    if "threads" in passes["required"] and not isinstance(passes.get("thread_ids"), list):
        raise ValueError("threads review requires assigned discussion IDs")
    for role, result in passes["results"].items():
        field = "thread_verdicts" if role == "threads" else "coverage"
        if not isinstance(result.get(field), dict):
            raise ValueError(f"missing {field} for {role}")


def whole_series(repo, old, version):
    current = changed_paths(repo, version["base"], version["head"])
    updates = changed_paths(repo, old["head"], version["head"])
    return dict(paths=sorted(set(current).union(updates)), carried_paths=dict.fromkeys(current))


def incremental_inventory(repo, previous, version, *, initial=None):
    if initial:
        return whole_series(repo, initial, version)
    if previous.get("passes") is None:
        raise ValueError("incremental review requires a previous review plan")
    old = previous.get("series_base") or previous["version"]
    base, head = version["base"], version["head"]
    changes = dict(changed_files(repo, old["head"], head))
    # A full review owes both rounds. A later Series pass can cover the outstanding
    # range once, even if a different round already examined that file.
    gaps = {}
    passes = previous["passes"]
    summary = coverage_summary(passes)
    # A missing independent Series pass owes the entire surviving diff, even
    # when every file was examined in the first round.
    if "series" in passes["required"] and "series" not in passes["results"]:
        gaps.update(dict.fromkeys(passes["paths"]))
    for key in ("file_coverage", "first_round_coverage", "series_coverage"):
        report = summary[key]
        if report:
            for path, reason in report["unreviewed"].items():
                gaps[path] = reason or gaps.get(path)
    rebased = old["base"] != base
    paths = set(changes.values())
    if not gaps and not rebased:
        return {"paths": sorted(paths), "carried_paths": {}}
    current_files = dict(changed_files(repo, base, head))
    current = set(current_files.values())
    if not previous.get("series_base") and "series" not in passes["results"]:
        gaps.update(dict.fromkeys(current))
    carried = {}
    for path, reason in gaps.items():
        path = changes.get(path, path)
        if path in current:
            carried[path] = reason
    if rebased:
        # Map base edits through each series' renames even when the head trees match.
        old_files = dict(changed_files(repo, old["base"], old["head"]))
        for before, after in changed_files(repo, old["base"], base):
            previous_path = old_files.get(before, before)
            paths.add(changes.get(previous_path, previous_path))
            paths.add(current_files.get(after, after))
        # Exclude target-only changes but keep files dropped from the old series.
        paths.intersection_update(current | {changes.get(p, p) for p in old_files.values()})
    return {"paths": sorted(paths | carried.keys()), "carried_paths": carried}


def file_coverage(paths, reports, carried=None):
    """Count each changed path once, across all reviewers who examined it."""
    remaining = dict.fromkeys(paths)
    remaining.update(carried or {})
    examined = set()
    for report in reports:
        if not isinstance(report, dict) or set(report) - {"reviewed", "skipped"}:
            raise ValueError("expected reviewed paths and optional skipped reasons")
        reviewed = report.get("reviewed")
        skipped = report.get("skipped", {})
        if not isinstance(reviewed, list) or not all(isinstance(p, str) for p in reviewed):
            raise ValueError("reviewed must be a list of changed paths")
        if not isinstance(skipped, dict) or not all(
            isinstance(reason, str) and reason.strip() for reason in skipped.values()
        ):
            raise ValueError("skipped must map changed paths to nonempty reasons")
        if set(reviewed) & skipped.keys() or (set(reviewed) | skipped.keys()) - remaining.keys():
            raise ValueError("coverage contains conflicting or out-of-diff paths")
        examined.update(reviewed)
        remaining.update(skipped)
    return {
        "total": len(remaining),
        "reviewed": len(examined),
        "unreviewed": {p: reason for p, reason in remaining.items() if p not in examined},
    }


def coverage_for(passes, role=None):
    if passes is None:
        return None
    results = passes["results"]
    if role and role not in results:
        return None
    roles = [role] if role else [name for name in results if name != "threads"]
    reports = (results[name]["coverage"] for name in roles)
    return file_coverage(passes["paths"], reports, None if role else passes.get("carried_paths"))


def first_round_coverage(passes):
    if not passes or not review_plan.FIRST.intersection(passes["required"]):
        return None
    reports = []
    for role in passes["required"]:
        if role not in review_plan.FIRST or role not in passes["results"]:
            continue
        receipt = passes["results"][role]
        reports.append(receipt["coverage"])
    return file_coverage(passes["paths"], reports)


def first_round_covered_skips(passes):
    """Keep an independent reviewer's explicit skip visible despite union coverage."""
    if not passes or not review_plan.FIRST.intersection(passes["required"]):
        return []
    results = passes.get("results", {})
    roles = [role for role in passes["required"] if role in review_plan.FIRST]
    reports = {role: results.get(role, {}).get("coverage", {}) for role in roles}
    # A single role cannot both review and skip a path.
    reviewed = {path for report in reports.values() for path in report.get("reviewed", ())}
    skipped = [
        dict(role=role, path=path, reason=reason)
        for role, report in reports.items()
        for path, reason in report.get("skipped", {}).items()
        if path in reviewed
    ]
    return sorted(skipped, key=lambda row: (row["path"], row["role"]))


def coverage_summary(passes):
    if passes is not None:
        require_inventory(passes)
    return {
        "file_coverage": coverage_for(passes),
        "first_round_coverage": first_round_coverage(passes),
        "first_round_covered_skips": first_round_covered_skips(passes),
        "series_coverage": coverage_for(passes, role="series"),
    }


def validate_findings(findings):
    if not isinstance(findings, list):
        raise ValueError("findings must be a list; use [] for a pass with no findings")
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != {*FINDING_SUMMARY, "evidence"}:
            raise ValueError("each finding needs location, cause, trigger, effect and evidence")
        for field in FINDING_SUMMARY:
            value = finding[field]
            if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
                raise ValueError(f"{field} must be a nonempty single line")
        evidence = finding["evidence"]
        if not isinstance(evidence, list) or not evidence or not all(
            isinstance(ref, str) and ref.strip() for ref in evidence
        ):
            raise ValueError("each finding needs a nonempty list of evidence references")


def report_fields(report):
    if (not isinstance(report, dict) or not isinstance(report.get("ids"), list)
            or set(report) not in ({"ids", "coverage"}, {"ids", "thread_verdicts"})):
        raise ValueError("report journal ids and either coverage or thread verdicts")
    if "coverage" in report and not isinstance(report["coverage"], dict):
        raise ValueError("coverage must be a file report")
    return report


def series_brief(passes):
    """Project first-round reports into a cause index; evidence stays with the coordinator."""
    required = passes.get("required") if isinstance(passes, dict) else None
    if not isinstance(required, list) or "tests" not in required or "series" not in required:
        raise ValueError("expected a full review plan with a series pass")
    results = passes.get("results")
    if not isinstance(results, dict):
        raise ValueError("expected first-round reports under results")
    candidates = {}
    for role in required:
        if role not in review_plan.FIRST:
            continue
        receipt = results.get(role)
        if not isinstance(receipt, dict):
            raise ValueError(f"collect the {role} pass before preparing the series brief")
        if "findings" not in receipt:
            raise ValueError(f"missing {role} finding report")
        validate_findings(receipt["findings"])
        for number, finding in enumerate(receipt["findings"], 1):
            summary = tuple(finding[field] for field in FINDING_SUMMARY)
            candidates.setdefault(summary, []).append(f"{role}-{number}")
    return {
        "candidates": [
            {"ids": ids, **dict(zip(FINDING_SUMMARY, summary))}
            for summary, ids in candidates.items()
        ],
    }


def validate_thread_verdicts(verdicts, assigned):
    if not isinstance(verdicts, dict) or set(verdicts) != set(assigned):
        raise ValueError("supply one verdict per assigned discussion ID")
    for row in verdicts.values():
        fields = {"status", "evidence", "remaining"}
        if not isinstance(row, dict) or set(row) - {"seen_at"} != fields:
            raise ValueError("a thread verdict needs status, evidence and remaining trigger")
        if "seen_at" in row and (not isinstance(row["seen_at"], str) or not row["seen_at"].strip()):
            raise ValueError("seen_at must identify the inspected discussion")
        if row["status"] not in (*RESOLVABLE, "partial", "unchanged", "unverified"):
            raise ValueError("unknown thread verdict")
        if not isinstance(row["evidence"], str) or not row["evidence"].strip():
            raise ValueError("supply evidence for each thread verdict")
        if row["status"] in RESOLVABLE:
            if row["remaining"] is not None:
                raise ValueError("a resolvable thread has no remaining trigger")
        elif not isinstance(row["remaining"], str) or not row["remaining"].strip():
            raise ValueError("describe the remaining trigger or uncertainty")


def record(passes, role, agent, *, models=None, coverage=None, findings=None,
           thread_verdicts=None, waived=()):
    require_inventory(passes)
    agent = agent.strip()
    if role not in passes["required"] or not agent:
        raise ValueError("expected an assigned role and reviewer ID")
    results = passes["results"]
    entry = {"agent": agent}
    if role == "threads" and role not in results and thread_verdicts is None:
        raise ValueError("supply thread_verdicts for the assigned discussions")
    if thread_verdicts is not None:
        if role != "threads":
            raise ValueError("only the threads reviewer reports thread verdicts")
        validate_thread_verdicts(thread_verdicts, passes["thread_ids"])
        for tid, verdict in thread_verdicts.items():
            if "seen_at" not in verdict and verdict["status"] != "unverified":
                raise ValueError(f"{tid}: {verdict['status']} requires the inspected seen_at")
        entry["thread_verdicts"] = thread_verdicts
    validate_findings(findings)
    entry["findings"] = findings
    if models is not None:
        entry["models"] = model_ids(models)
    if coverage is None and role not in results and role != "threads":
        raise ValueError(f"{role} requires coverage; report every path in its assignment")
    if coverage is not None:
        if role == "threads":
            raise ValueError("threads cannot report file coverage")
        file_coverage(passes["paths"], [coverage])
        assigned = passes.get("assigned_paths", {}).get(role)
        if assigned is not None or role == "series":
            accounted = set(coverage["reviewed"]) | coverage.get("skipped", {}).keys()
            if accounted != set(assigned if assigned is not None else passes["paths"]):
                raise ValueError(
                    f"report every path as reviewed or skipped with a reason in the {role} pass"
                )
        entry["coverage"] = coverage
    if role in results:
        previous = results[role]
        if any(key in previous and previous[key] != value for key, value in entry.items()):
            raise ValueError("a different result was already recorded for this pass")
        previous.update(entry)
        return
    if any(row["agent"] == agent for row in results.values()):
        raise ValueError("each pass needs a fresh reviewer")
    first = review_plan.FIRST.intersection(passes["required"])
    if role == "series" and first - results.keys() - set(waived):
        raise ValueError("collect the first round before the series pass")
    results[role] = entry


def unverified_threads(passes):
    reports = passes["results"].get("threads", {}).get("thread_verdicts", {})
    verdicts = {tid: row["status"] for tid, row in reports.items()}
    verdicts.update(passes.get("rechecked", {}))
    return {tid for tid in passes.get("thread_ids", ())
            if verdicts.get(tid, "unverified") == "unverified"}


def incomplete_roles(passes):
    """Credit each assigned check independently of other reviewers' coverage."""
    results = passes["results"]
    roles = set(passes["required"]) - results.keys()
    roles.update(role for role, result in results.items()
                 if result.get("coverage", {}).get("skipped"))
    if unverified_threads(passes):
        roles.add("threads")
    return roles


def completeness(passes):
    return "partial" if passes is None or incomplete_roles(passes) else "complete"


def reviewer_models(passes):
    sources = [passes["results"][role] for role in passes["required"] if role in passes["results"]]
    sources.extend(passes.get("attempts", {}).values())
    sources.extend(entry for key, entry in passes.get("carried_candidates", {}).items()
                   if passes.get("decisions", {}).get(key, {}).get("status") == "published")
    return model_ids([model for source in sources for model in source.get("models", [])])


def follow_up(previous, current):
    """Update discussion evidence without replacing this revision's file work."""
    if not current:
        return previous
    previous["thread_ids"] = sorted(set(previous.get("thread_ids", ())) |
                                    set(current["thread_ids"]))
    if "threads" not in previous["required"]:
        previous["required"].append("threads")
    for tid in current["thread_ids"]:
        previous.get("rechecked", {}).pop(tid, None)
    old = previous["results"].pop("threads", None)
    if old:
        for tid, verdict in old["thread_verdicts"].items():
            if tid not in current["thread_ids"]:
                previous.setdefault("rechecked", {}).setdefault(tid, verdict["status"])
    previous.setdefault("rechecked", {}).update(current.get("rechecked", {}))
    if "threads" in current["results"]:
        previous["results"]["threads"] = current["results"]["threads"]
    for field in ("interruptions", "issued_at", "recorded_at"):
        previous.get(field, {}).pop("threads", None)
        if "threads" in current.get(field, {}):
            previous.setdefault(field, {})["threads"] = current[field]["threads"]
    previous.setdefault("attempts", {}).update(current.get("attempts", {}))
    return previous


def require_results(plan):
    if plan.get("finished") or (plan["action"] == "follow_up" and "passes" not in plan):
        return
    passes = plan.get("passes")
    if passes is None:
        raise ValueError("select the reviewer assignments with plan-passes")
    require_inventory(passes)
    missing = review_plan.next_step(plan)["pending_roles"]
    if missing:
        raise ValueError("missing reviewer results: " + ", ".join(missing))
