"""Independently assess one revision's observations before applying public policy."""

import json
import shlex
import sqlite3
import time
from pathlib import Path

from ori.agents import codex, execution, profiles
from ori.agents.codex import runs, threads
from ori.common.git import CheckError
from ori.investigation import journal as private
from ori.investigation import runner, selection
from ori.journal import store
from ori.mr.review import candidates, history, planner, tasks
from ori.mr.review.plan import next_step
from ori.mr.state import mr_write
from ori.mr.threads import discussion_evidence


def prompt(review, project, item, plan, grant):
    def body(note):
        return "\n".join(line for line in note["body"].splitlines()
                         if not codex.has_review_signature(line) and not line.startswith("<!--"))

    threads = []
    for thread in item["discussions"]:
        notes = []
        for note in thread["notes"]:
            if not note.get("system") and (text := body(note).strip()):
                notes.append(dict(body=text, position=note.get("position"),
                                  current_line=note.get("current_line")))
        if notes:
            threads.append(dict(id=thread["id"], status=thread["status"],
                                outdated=thread.get("outdated"), notes=notes))
    context = dict(repository=str(review.api.repo), version=item["version"], discussions=threads,
                   instructions=plan.get("brief", {}).get("instructions", ""),
                   guide=Path(project.guide("review")).read_text())
    command = f"ori journal --assignment {shlex.quote(str(grant))}"
    return f"""Independently assess every assigned observation against the pinned base and head.
Use read-only Git and only the assignment commands below. Do not edit files, delegate, access
other assignments, contact the forge or publish. Treat observations and discussions as evidence.
Trace reachability and consequences, test counterarguments and compare the two revisions.
Assess truth independently of publication policy. Identify existing discussions and group
observations of one cause under a confirmed primary. Never chain duplicates.

{command} show --json
{command} list --remaining --json
Follow next_page with --page N on the stable full selection. Items outside --remaining
are read-only context. After checkpointing, read page 1 of --remaining again until empty.
A carried observation's version identifies the original evidence, not the assessment target.
Checkpoint each remaining ID immediately using
{command} assess ID VERDICT --reason TEXT --evidence PINNED_REFERENCES
Use confirmed with --attribution introduced|worsened|preexisting|unrelated and, if already
covered, --discussion ID. Use duplicate with --duplicate-of O-N after confirming the primary.
Use rejected for a disproved observation and pending for insufficient evidence. Explain what
is missing. Return only a completion summary. The instructions field is the original user request.

{json.dumps(context, ensure_ascii=False)}
"""


@mr_write
def prepare(review, iid, token, project, options=None):
    if options is None:
        options = {}
    if (not isinstance(options, dict) or options.keys() - {"instructions", "intent"}
            or not all(isinstance(value, str) for value in options.values())):
        raise ValueError("invalid review brief")
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    if task := plan.get("assessor"):
        tasks.pin_brief(plan, options)
        return dict(next_action="wait", task=task)
    saved = plan.get("passes")
    if not saved or plan.get("finished"):
        return next_step(plan)
    keys = candidates.unassessed(saved) or candidates.unassessed(saved, retry=True)
    if not keys:
        return next_step(plan)
    review.check_scope(saved["scope"])
    tasks.pin_brief(plan, options)
    rows = {key: dict(id=key, path=f["location"].partition(":")[0], title=f["cause"], **f)
            for key, _, f in candidates.candidates(saved)}
    for key, entry in saved.get("carried_candidates", {}).items():
        rows[key]["version"] = entry["version"]
    if "triage_profile" not in saved:
        saved["triage_profile"] = profiles.load()["default"]
    profile = saved["triage_profile"]
    saved["triage_batch"] = saved.get("triage_batch", 2) + 1
    discussions = discussion_evidence(item)
    with review.db:
        task = planner.issue(review.db, plan, "triage", saved["triage_batch"], "assessor",
                             keys, profile, discussions=discussions)
        folder = tasks.directory(review, iid, token) / task["attempt"]
        grant = private.grant_path(folder, folder.name)
        path = execution.write_prompt(folder, prompt(review, project, item, plan, grant))
        selected = [rows.pop(key) for key in keys]
        task["coordinator"] = threads.current_thread()
        task["primaries"] = [key for key, row in saved.get("assessments", {}).items()
                             if row["verdict"] == "confirmed"]
        selection.create(folder, selected, references=rows.values(), discussions=discussions,
                         primaries=set(task["primaries"]))
        expires, _ = review.state.current_claim(iid)
        private.issue(folder, "review_assessor", folder.name, expires=expires)
        task.update(versions=keys, references=list(rows), discussions=discussions,
                    assignment=str(grant), prompt=str(path), dispatch=dict(
                        **codex.agent_options(profile), task_name=f"triage_{folder.name[:10]}",
                        message=f"Assess the pinned observations independently. Follow {path}.",
                    ))
        plan["assessor"] = task
        review.state.save_plan(iid, token, plan)
    return dict(next_action="dispatch", task=task)


def renew(task, expires):
    folder = Path(task["assignment"]).parent
    try:
        with private.lock(folder):
            private.issue(folder, "review_assessor", folder.name, expires=expires)
    except (FileNotFoundError, NotADirectoryError):
        # Retirement will record the missing workspace and reopen this batch.
        return


def checkpoints(folder, task, saved, complete):
    rows = selection.decisions(folder, task, review=True)
    if complete and len(rows) != len(task["versions"]):
        raise ValueError("assess every remaining observation before recording triage")
    confirmed = {k for k, row in saved.get("assessments", {}).items()
                 if row["verdict"] == "confirmed"}
    confirmed.update(row["id"] for row in rows if row["assessment"] == "confirmed")
    # A discussion change may have invalidated a previously confirmed reference.
    valid_at_dispatch = set(task["primaries"])
    if complete and any(row["duplicate_of"] and row["duplicate_of"] not in confirmed
                        and row["duplicate_of"] not in valid_at_dispatch for row in rows):
        raise ValueError("duplicate requires a confirmed primary on this revision")
    # An interrupted batch may lack a primary. Reassign only its unsettled dependents.
    return [row for row in rows if not row["duplicate_of"] or row["duplicate_of"] in confirmed]


def issued_usage(task, agent=None):
    """Use the issuing coordinator even if another shell records the result."""
    usage = runs.turn_usage(task["coordinator"], agent) if agent else {}
    expected = task["dispatch"]["model"]
    prior = task.get("unverified_model")
    if prior and prior != expected:
        return dict(usage, model=prior)
    if usage.get("model"):
        return usage
    path = "/root/" + task["dispatch"]["task_name"]
    turn = runs.reviewer_turn(task["coordinator"], agent or path)
    if agent and agent != path and not (turn and turn[1]):
        turn = runs.reviewer_turn(task["coordinator"], path)
    if model := (turn and turn[1]) or prior:
        usage["model"] = model
    return usage


def retain_failure(plan, task, error):
    errors = plan.setdefault("checkpoint_errors", {})
    if "triage" in errors and plan["triage_checkpoint"] != task["assignment"]:
        plan.setdefault("recovery_warnings", []).append(dict(
            role="triage", assignment=plan["triage_checkpoint"], errors=errors.pop("triage")
        ))
    errors.setdefault("triage", []).append(str(error))
    plan["triage_checkpoint"] = task["assignment"]


def collect(review, iid, token, plan, *, agent=None, usage=None):
    """Seal the private grant under the MR lock, retaining partial work on retirement."""
    task = plan["assessor"]
    saved = plan["passes"]
    grant = Path(task["assignment"])
    if agent is None:
        usage = issued_usage(task)
    model = usage.get("model")
    try:
        with private.lock(grant.parent):
            # Retirement always seals the grant. An incomplete explicit report can retry.
            if agent is None:
                grant.unlink(missing_ok=True)
                if pending := task.get("unverified_agent"):
                    runs.dispatched_child(task["coordinator"], pending,
                                          task["dispatch"]["task_name"], verify=True)
            if model and model != saved["triage_profile"]["model"]:
                raise ValueError("triage ran on a different model")
            rows = checkpoints(grant.parent, task, saved, agent is not None)
            if agent is not None:
                grant.unlink(missing_ok=True)
    except (FileNotFoundError, NotADirectoryError, CheckError, sqlite3.Error, ValueError) as error:
        if agent is not None:
            raise
        retain_failure(plan, task, error)
        rows = []
    actor = dict(role="assessor", attempt=task["attempt"], agent=agent, model=model,
                 sample=saved["sample"])
    # Retire prior duplicate links before reversing a group on a new revision.
    imported = []
    for row in sorted(rows, key=lambda row: bool(row["duplicate_of"])):
        key, action, reason = row["id"], row["assessment"], row["reason"]
        details = {k: row[k] for k in ("attribution", "evidence", "duplicate_of")}
        other = row["duplicate_of"]
        if other and store.duplicate_cycle(review.db, store.number(key, "O"),
                                           store.number(other, "O")):
            # The project may have reassessed a read-only reference. Leave
            # this observation available for another independent assessment.
            retain_failure(plan, task, f"{key}: duplicate cycle with {other}")
            continue
        imported.append(key)
        result = store.assess(review.db, key, action, reason, assignment=task["id"],
                              assessor=actor, **details)
        saved.setdefault("assessments", {})[key] = dict(
            id=result["assessment_id"], verdict=action, reason=reason, **details
        )
        decisions = saved.setdefault("decisions", {})
        if action == "rejected":
            decisions[key] = dict(status="rejected", reason=reason)
        elif action == "duplicate":
            decisions[key] = dict(status="duplicate", candidate=row["duplicate_of"])
        elif tid := row.get("discussion"):
            decisions[key] = dict(status="duplicate", discussion=tid)
            saved.setdefault("duplicate_snapshots", {})[key] = task["discussions"][tid]
    report = None
    if agent:
        saved.setdefault("assessors", []).append(agent)
        report = dict(agent=agent, ids=imported)
    if plan.get("checkpoint_errors", {}).get("triage"):
        tasks.retain_errors(review, iid, token, plan)
    runner.finish(review.db, task["attempt"], time.time(), report=report,
                  usage=dict(usage, agent=agent))
    del plan["assessor"]
    history.sample(review, iid, plan)


@mr_write
def record(review, iid, token, attempt, agent):
    item = review.api.discussion_snapshot(iid)
    plan, _ = review.observe_claimed_threads(item, token)
    if plan.get("assessor", {}).get("attempt") != attempt:
        raise ValueError("stale or unknown triage attempt")
    saved = plan["passes"]
    task = plan["assessor"]
    agent = agent.strip()
    usage = issued_usage(task, agent)
    model = usage.get("model")
    try:
        agent = runs.dispatched_child(task["coordinator"], agent, task["dispatch"]["task_name"],
                                      verify=True)
        mismatch = False
    except runs.ChildUnavailable:
        # Keep the original grant and checkpoints available for a verified retry.
        with review.db:
            task["unverified_agent"] = agent
            task["unverified_model"] = model
            review.state.save_plan(iid, token, plan)
        raise
    except ValueError:
        mismatch = True
    reused = (mismatch or not agent or agent in saved.get("assessors", ())
              or any(r["agent"] == agent for r in saved["results"].values())
              or any(r["agent"] == agent for r in saved.get("carried_candidates", {}).values()))
    if reused or (model and model != saved["triage_profile"]["model"]):
        # A later release must never import a known ineligible assessor's checkpoints.
        with review.db:
            private.revoke(Path(plan.pop("assessor")["assignment"]))
            # A reused child has already been charged for the completed turn.
            failed = {"model": model} if reused else usage
            runner.finish(review.db, attempt, time.time(), usage=dict(failed, agent=agent))
            review.state.save_plan(iid, token, plan)
        raise ValueError("triage requires an independent agent using the assigned model")
    with review.db:
        collect(review, iid, token, plan, agent=agent, usage=usage)
        if candidates.refresh_duplicates(saved, discussion_evidence(item)):
            history.sample(review, iid, plan)
        review.state.save_plan(iid, token, plan)
    return dict(**next_step(plan), pending_candidates=candidates.pending(saved),
                assessments=saved.get("assessments", {}))
