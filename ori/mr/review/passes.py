"""Plan and record the reviewer results for one pinned review assignment."""

import os
import subprocess

from ori.mr.model import model_ids
from ori.mr.review import plan as review_plan
from ori.mr.review.plan import role_of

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
    if scope in {"standard", "kernel"}:
        documentation_only = bool(changes) and all(
            old.endswith(".md") and new.endswith(".md") for old, new in changes
        )
        roles = ["tests"] if documentation_only else ["code", "tests"]
        if scope == "kernel" and not documentation_only:
            roles.append("kernel")
        return [*roles, *discussions]
    raise ValueError("invalid scope for this review action")


def changed_files(repo, base, head):
    """Return old and new paths for every change, including renames."""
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
        field = "thread_verdicts" if role_of(role) == "threads" else "coverage"
        if not isinstance(result.get(field), dict):
            raise ValueError(f"missing {field} for {role}")


def revision_changes(repo, version, previous=None):
    """Cover the full current range and any changes removed by this update."""
    current = changed_files(repo, version["base"], version["head"])
    if previous is None:
        return current

    # Compare both MR ranges so unrelated changes on a new target stay out.
    # Either endpoint of a previous rename can return in the new tree.
    old = changed_files(repo, previous["base"], previous["head"])
    covered = {path for pair in current for path in pair}
    missing = {path for pair in old for path in pair} - covered
    if not missing:
        return current
    # Git can pair a dropped path with an unrelated target change as a rename.
    # Classify both endpoints only when both belong to the review.
    paths = covered | missing
    for before, after in changed_files(repo, previous["head"], version["head"]):
        if before in missing or after in missing:
            current.append((before if before in paths else after,
                            after if after in paths else before))
    return current


def file_coverage(paths, reports):
    """Count each changed path once, across all reviewers who examined it."""
    remaining = dict.fromkeys(paths)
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


def coverage_for(passes):
    if passes is None:
        return None
    reports = (row["coverage"] for row in
               (passes.get("in_progress", {}) | passes["results"]).values() if "coverage" in row)
    return file_coverage(passes["paths"], reports)


def coverage_summary(passes):
    """Keep independent skips visible even when a peer read the file."""
    if passes is not None:
        require_inventory(passes)
    coverage = coverage_for(passes)
    skips = []
    reports = (passes.get("in_progress", {}) | passes["results"]) if passes else {}
    for slot, row in reports.items():
        for path, reason in row.get("coverage", {}).get("skipped", {}).items():
            if path not in coverage["unreviewed"]:
                skips.append(dict(role=slot, path=path, reason=reason))
    return dict(file_coverage=coverage,
                covered_skips=sorted(skips, key=lambda row: (row["path"], row["role"])))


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
            or set(report) not in ({"ids", "coverage"}, {"ids"})):
        raise ValueError("report journal ids and file coverage for file assignments")
    if "coverage" in report and not isinstance(report["coverage"], dict):
        raise ValueError("coverage must be a file report")
    return report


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
           thread_verdicts=None):
    require_inventory(passes)
    agent = agent.strip()
    if role not in passes["required"] or not agent:
        raise ValueError("expected an assigned role and reviewer ID")
    results = passes["results"]
    entry = dict(agent=agent, slot=role, role=role_of(role))
    if role_of(role) == "threads" and role not in results and thread_verdicts is None:
        raise ValueError("supply thread_verdicts for the assigned discussions")
    if thread_verdicts is not None:
        if role_of(role) != "threads":
            raise ValueError("only the threads reviewer reports thread verdicts")
        # A slot can also hold votes outside the current grant, including a split
        # awaiting arbitration. Never allow the report to invent another discussion.
        prior = review_plan.thread_reports(passes).get(role, {})
        validate_thread_verdicts(thread_verdicts, set(passes["thread_ids"]) | prior.keys())
        for tid, verdict in thread_verdicts.items():
            if "seen_at" not in verdict and verdict["status"] != "unverified":
                raise ValueError(f"{tid}: {verdict['status']} requires the inspected seen_at")
        entry["thread_verdicts"] = thread_verdicts
    validate_findings(findings)
    entry["findings"] = findings
    if models is not None:
        entry["models"] = model_ids(models)
    if coverage is None and role not in results and role_of(role) != "threads":
        raise ValueError(f"{role} requires coverage; report every path in its assignment")
    if coverage is not None:
        if role_of(role) == "threads":
            raise ValueError("threads cannot report file coverage")
        file_coverage(passes["paths"], [coverage])
        assigned = passes.get("assigned_paths", {}).get(role)
        if assigned is not None:
            accounted = set(coverage["reviewed"]) | coverage.get("skipped", {}).keys()
            if accounted != set(assigned):
                raise ValueError(
                    f"report every path as reviewed or skipped with a reason in the {role} pass"
                )
            # A manual retry assigns just the gaps. A replay of its receipt must
            # reconstruct the same cumulative coverage after the first acceptance.
            prior = results.get(role) or passes.get("in_progress", {}).get(role, {})
            reviewed = prior.get("coverage", {}).get("reviewed", ())
            kept = [path for path in reviewed if path not in accounted]
            coverage = dict(coverage, reviewed=kept + coverage["reviewed"])
        entry["coverage"] = coverage
    if role in results:
        previous = results[role]
        if any(previous.get(key) != value for key, value in entry.items()):
            raise ValueError("a different result was already recorded for this pass")
        return
    if agent in passes.get("assessors", ()) or any(r["agent"] == agent for r in results.values()):
        raise ValueError("each pass needs a fresh reviewer")
    results[role] = entry


def thread_verdicts(passes):
    """A discussion can reach consensus before any reviewer finishes the batch."""
    slots = [slot for slot in passes.get("required", ()) if role_of(slot) == "threads"]
    if not slots:
        return {}
    reports = review_plan.thread_reports(passes)
    votes = [reports.get(slot, {}) for slot in slots]
    verdicts = {}
    for tid in set.intersection(*(set(report) for report in votes)):
        if len({(r[tid]["status"], r[tid].get("seen_at")) for r in votes}) == 1:
            verdicts[tid] = votes[0][tid]
        else:
            verdicts[tid] = dict(status="unverified")
    return verdicts


def assigned_threads(passes):
    """Include earlier batches and discussions discovered only by the coordinator."""
    return set(passes.get("thread_ids", ())).union(
        passes.get("thread_seen", ()), passes.get("rechecked", ())
    ).difference(passes.get("closed_threads", ()))


def with_closures(passes, item):
    """Keep receipts for closed discussions without treating them as outstanding work."""
    if not passes:
        return passes
    closed = {d["id"] for d in item["discussions"] if d["status"] == "resolved"}
    return exclude_closed(passes, closed)


def exclude_closed(passes, closed):
    assigned = assigned_threads(dict(passes, closed_threads=[]))
    return dict(passes, closed_threads=sorted(assigned & closed))


def unverified_threads(passes):
    reports = thread_verdicts(passes)
    verdicts = {tid: row["status"] for tid, row in reports.items()}
    verdicts.update(passes.get("rechecked", {}))
    return {tid for tid in assigned_threads(passes)
            if verdicts.get(tid, "unverified") == "unverified"}


def thread_checks(passes, open_ids, budget, changed=()):
    """Progress counts discussions once, regardless of parallel reviewers or retries."""
    assigned = assigned_threads(passes)
    changed = assigned.intersection(changed)
    gaps = unverified_threads(passes) | changed
    failures = {tid: n for tid, n in budget.get("threads", {}).items() if tid in open_ids}
    exhausted = review_plan.exhausted_threads(budget) & gaps & set(open_ids)
    return dict(total=len(assigned), verified=len(assigned - gaps), failures=failures,
                exhausted=sorted(exhausted))


def with_rechecks(passes, rechecked):
    """Project coordinator verdicts without changing a running reviewer's assignment."""
    if not rechecked:
        return passes
    statuses = {tid: row["status"] for tid, row in rechecked.items()}
    updated = dict(passes, rechecked=passes.get("rechecked", {}) | statuses)
    seen = passes.get("thread_seen", {})
    changed = {tid: row["seen_at"] for tid, row in rechecked.items()
               if seen.get(tid) != row["seen_at"]}
    if changed:
        updated["thread_seen"] = seen | changed
        if "thread_ids" in passes:
            updated["thread_ids"] = [tid for tid in passes["thread_ids"] if tid not in changed]
    return updated


def incomplete_roles(passes):
    """Credit each assigned check independently of other reviewers' coverage."""
    results = passes["results"]
    roles = {s for s in passes["required"] if role_of(s) != "threads" and s not in results}
    roles.update(role for role, result in results.items()
                 if result.get("coverage", {}).get("skipped"))
    if unverified_threads(passes):
        # A late discussion can need a recheck even on a files-only plan.
        slots = {slot for slot in passes["required"] if role_of(slot) == "threads"}
        roles.update(slots or {"threads"})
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
    """Project a live or finished discussion check onto this revision's file work."""
    if not current:
        return previous
    touched = assigned_threads(current)
    if not touched and not current.get("issued_at"):
        return previous
    merged = previous.copy()
    # Only the last batch determines waivers. Keep cumulative coverage in thread_seen.
    merged["thread_ids"] = current["thread_ids"]
    merged["thread_seen"] = previous.get("thread_seen", {}) | current.get("thread_seen", {})
    settled = previous.get("rechecked", {}).copy()
    for tid, verdict in thread_verdicts(previous).items():
        settled.setdefault(tid, verdict["status"])
    for tid in touched:
        settled.pop(tid, None)
    merged["rechecked"] = settled | current.get("rechecked", {})
    # Compare only reports from the same assignment snapshot.
    files = [s for s in previous["required"] if role_of(s) != "threads"]
    merged["required"] = files + current["required"]
    merged["passive_threads"] = current.get("passive_threads", [])
    for field in ("results", "in_progress", "assignments", "interruptions", "issued_at",
                  "recorded_at"):
        saved = previous.get(field, {})
        merged[field] = {s: saved[s] for s in files if s in saved} | current.get(field, {})
    # Untouched, incomplete votes belong to the discussion, not to the last batch.
    # Preserve only the votes, without copying private findings into a new report.
    for slot, votes in review_plan.thread_reports(previous).items():
        keep = {tid: row for tid, row in votes.items() if tid not in touched and tid not in settled}
        if not keep or slot not in current["required"]:
            continue
        reports = merged["results"] if slot in merged["results"] else merged["in_progress"]
        prior = reports.get(slot, dict(slot=slot, role="threads", agent=None, ids=[], findings=[]))
        reports[slot] = dict(prior, thread_verdicts=keep | prior.get("thread_verdicts", {}))
    merged["attempts"] = previous.get("attempts", {}) | current.get("attempts", {})
    return merged


def retry_files(passes):
    """Retry missing reports and skipped paths under new immutable assignments."""
    files = {slot for slot in incomplete_roles(passes) if role_of(slot) != "threads"}
    if not files:
        return
    passes["file_batch"] = passes.get("file_batch", 1) + 1
    for slot in files:
        if prior := passes["results"].pop(slot, None):
            passes.setdefault("assigned_paths", {})[slot] = list(prior["coverage"]["skipped"])
            passes.setdefault("in_progress", {})[slot] = prior
        for key in ("issued_at", "recorded_at"):
            passes.get(key, {}).pop(slot, None)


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
