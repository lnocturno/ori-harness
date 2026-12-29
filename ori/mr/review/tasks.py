"""Build independent reviewer assignments from a single live claim snapshot."""

import json
import re
import shutil
import time
from pathlib import Path

from ori.agents.execution import write_prompt
from ori.mr.model import digest
from ori.mr.review import candidates, passes, plan
from ori.mr.state import mr_write
from ori.mr.threads import discussion_evidence

ROOT = Path(__file__).resolve().parents[3]
TEST_PATH = re.compile(
    r"(^|/)(tests?|selftests|kunit|docs?|testing)(/|$)|(^|/)test_|(_test|_kunit)\.|\.md$",
    re.I,
)

ROLES = {
    "code": "Compare production behavior at base and head. Trace unintended effects across "
            "component boundaries.",
    "tests": "Assess whether tests and supporting changes establish the intended behavior. "
             "Follow production behavior as needed to identify incorrect assumptions, "
             "coverage gaps and missed regressions.",
    "kernel": "Review the production changes independently and in depth using the supplied "
              "kernel guide and its relevant technical references. Investigate the complete "
              "affected behavior. Verify kernel guarantees against the target version and cite "
              "the relevant sections and code. Return the report here even if a guide suggests "
              "a file or submission.",
    "series": "Review the entire series independently, including interactions between commits, "
              "production code, tests and coverage gaps. Look for additional defects even when "
              "the index is empty. Identify contradictions by candidate ID and code location.",
    "delta": "Review the effects of new, rewritten and removed changes since the previous head, "
             "including tests and interactions with the current base. Inspect the entire current "
             "series for carried paths and preserve their original attribution.",
    "threads": "Reassess each assigned discussion independently against the current code. "
               "Check the author's argument and whether the original failure remains possible, "
               "including fixes elsewhere. Return a verdict for every ID, even if missing.",
}


def index_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS discussion_summaries (
        scope TEXT, iid INTEGER, discussion TEXT, snapshot TEXT, summary TEXT,
        PRIMARY KEY (scope, iid, discussion)
    )""")


def save_summary(review, item, tid, stamp, summary):
    review.db.execute(
        "INSERT OR REPLACE INTO discussion_summaries VALUES (?,?,?,?,?)",
        (review.scope, item["iid"], tid, stamp, json.dumps(summary)),
    )


def remember_publications(review, item, saved):
    """Reuse only an unchanged original finding with a confirmed publication."""
    if not saved:
        return
    by_id = {d["id"]: d for d in item["discussions"]}
    snapshots = discussion_evidence(item)
    for key, _, finding in candidates.candidates(saved):
        decision = saved.get("decisions", {}).get(key, {})
        if decision.get("status") != "published":
            continue
        tid = decision["discussion"]
        thread = by_id.get(tid)
        if (thread and tid in snapshots and len(thread["notes"]) == 1
                and review.findings.original_root(item["iid"], tid, thread["notes"][0])):
            index_table(review.db)
            save_summary(review, item, tid, snapshots[tid],
                         {field: finding[field] for field in passes.FINDING_SUMMARY})


def history(review, item, updates):
    index_table(review.db)
    saved = {tid: (stamp, json.loads(summary)) for tid, stamp, summary in review.db.execute(
        "SELECT discussion,snapshot,summary FROM discussion_summaries WHERE scope=? AND iid=?",
        (review.scope, item["iid"]),
    )}
    stamps = discussion_evidence(item)
    if not isinstance(updates, dict) or updates.keys() - stamps.keys():
        raise ValueError("expected summaries keyed by current discussion IDs")
    known, changed = [], {}
    for d in item["discussions"]:
        tid = d["id"]
        if tid not in stamps:
            continue
        stamp = stamps[tid]
        previous, summary = saved.get(tid, (None, None))
        if tid in updates:
            row = updates[tid]
            if (not isinstance(row, dict) or row.get("at") != stamp
                    or not isinstance(row.get("summary"), str) or not row["summary"].strip()):
                raise ValueError(f"{tid}: expected the current at and a nonempty summary")
            summary = row["summary"]
            save_summary(review, item, tid, stamp, summary)
        elif previous != stamp:
            changed[tid] = dict(at=stamp, previous=summary, discussion=d)
            continue
        known.append(dict(id=tid, status=d["status"], outdated=d.get("outdated"),
                          summary=summary))
    return known, changed


def paths_for(saved, options):
    paths = saved["paths"]
    roles = saved["required"]
    if "code" not in roles:
        if "tests" in options or "shared" in options:
            raise ValueError("path overrides require a production pass")
        return {r: paths for r in roles if r != "threads"}
    tests = options.get("tests", [p for p in paths if TEST_PATH.search(p)])
    shared = options.get("shared", [])
    for values in (tests, shared):
        if not isinstance(values, list) or not all(
            isinstance(p, str) and p in paths for p in values
        ):
            raise ValueError("expected paths from this plan")
    production = [p for p in paths if p not in tests or p in shared]
    assigned = dict(code=production, tests=[p for p in paths if p in tests or p in shared],
                    series=paths)
    if "kernel" in roles:
        assigned["kernel"] = production
    return assigned


def brief(role, item, active, context, known, previous):
    saved = active["passes"]
    payload = dict(repository=context["repository"], request=item["web_url"],
                   version=item["version"], known=known)
    change = dict(title=item["title"], author_intent=context.get("intent") or "unknown")
    directions = [ROLES[role]]
    if known:
        directions.append("Explain any recurrence or worse impact without repeating known causes.")
    if role == "kernel":
        payload["kernel_guide"] = str(ROOT / "vendor/review-prompts/kernel/review-core.md")
    if role == "series":
        payload.update(passes.series_brief(saved, interrupted=active.get("interrupted")))
        payload["unreviewed"] = passes.first_round_coverage(saved)["unreviewed"]
        payload["covered_skips"] = passes.first_round_covered_skips(saved)
    if role in ("threads", "delta"):
        payload["previous"] = previous
        directions.append("For a changed base compare both series and their range-diff. "
                          "Otherwise compare the previous and current heads.")
    if role == "threads":
        payload["thread_ids"] = saved["thread_ids"]
        payload["discussions"] = [
            {k: d[k] for k in ("id", "status", "outdated", "notes", "seen_at") if k in d}
            for d in item["discussions"] if d["id"] in saved["thread_ids"]
        ]
        report = ("Include thread_verdicts keyed by ID with status (fixed, withdrawn if "
                  "mistaken, partial, unchanged or unverified), evidence, remaining (null "
                  "for fixed or withdrawn) and the supplied seen_at. For missing evidence "
                  "use unverified and omit absent seen_at.")
    else:
        payload["paths"] = saved["assigned_paths"][role]
        if role == "delta":
            payload["carried_paths"] = saved["carried_paths"]
        report = ("Account for exactly the assigned paths in coverage.reviewed (list) and "
                  "coverage.skipped (path to reason).")
    return "\n\n".join([
        context["guide"],
        "## Your responsibility", "\n".join(directions),
        "## User instructions", context.get("instructions") or "None supplied.",
        "## Proposed change", json.dumps(change, ensure_ascii=False, indent=2),
        "## Review evidence", json.dumps(payload, ensure_ascii=False, indent=2),
        "## Expected report", report,
        "Return findings (an empty list if none) with single-line location, cause, trigger, "
        "effect and an evidence list of pinned references. Keep answers and uncertainties "
        "separate from findings.",
    ])


def directory(review, iid, token):
    if review.state.lock_dir:
        return (review.state.lock_dir.parent / "review-tasks"
                / digest([review.scope, iid, token]))
    raise ValueError("review tasks need a persistent journal")


def cleanup(review, iid, token):
    if token and review.state.lock_dir:
        shutil.rmtree(directory(review, iid, token), ignore_errors=True)


@mr_write
def prepare(review, iid, token, project, options):
    if (not isinstance(options, dict) or options.keys() - {
        "instructions", "intent", "tests", "shared", "summaries", "interrupted"
    } or not all(isinstance(options.get(k, ""), str) for k in ("instructions", "intent"))):
        raise ValueError("invalid review task inputs")
    item = review.api.discussion_snapshot(iid)
    active, _ = review.observe_claimed_threads(item, token)
    if "interrupted" in options:
        plan.interrupt_first_round(active, options["interrupted"])
    ready = plan.next_step(active)["ready_roles"]
    if not ready:
        raise ValueError("no reviewer tasks ready")
    saved = active["passes"]
    review.check_scope(saved["scope"])
    previous = None
    if active["action"] == "incremental_review":
        previous = review.state.checkpoint(iid)["version"]
    context = active.setdefault("brief", {})
    paths = saved.get("assigned_paths", context.get("paths"))
    if paths is None or "tests" in options or "shared" in options:
        paths = paths_for(saved, options)
        if saved.get("assigned_paths", paths) != paths:
            raise ValueError("cannot change issued assignments")
    for key in ("intent", "instructions"):
        if key in options:
            context[key] = options[key]
    with review.db:
        known, changed = history(review, item, options.get("summaries", {}))
        if changed:
            context["paths"] = paths
        else:
            context.pop("paths", None)
            saved["assigned_paths"] = paths
        review.state.save_plan(iid, token, active)
    if changed:
        return dict(next_action="summarize", changed=changed, tasks=[])
    folder = directory(review, iid, token)
    request = f"{project.name} {review.api.reference(iid)}"
    # Local paths and guide text belong to this round, outside the saved user brief.
    context = dict(context, repository=str(review.api.repo),
                   guide=Path(project.guide("review")).read_text().strip())
    tasks = []
    for role in ready:
        text = brief(role, item, active, context, known, previous)
        # A refreshed brief must never change a running reviewer's input.
        output = folder / digest([role, text])
        path = output / "prompt.txt"
        if not path.exists():
            path = write_prompt(output, text)
        elif path.read_text() != text:
            raise ValueError("private reviewer assignment differs from the issued brief")
        tasks.append(dict(role=role, prompt=str(path), dispatch=dict(
            agent_type="ori_personal_reviewer", fork_turns="none",
            task_name=f"{role}_{folder.name[:10]}",
            message=(f"Review {request} independently as {role}. Follow the assignment at "
                     f"{path} and report to the coordinator."),
        )))
    with review.db:
        active["issued"] = ready
        for role in ready:
            active["passes"].setdefault("issued_at", {}).setdefault(role, int(time.time()))
        review.state.save_plan(iid, token, active)
    return dict(next_action="dispatch", tasks=tasks, assigned_paths=paths)
