"""Coordinate independent investigations and one editor per project."""

import fcntl
import json
import shutil
import sys
import tempfile
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

from ori.agents import tasks
from ori.audit import investigation, repair, series
from ori.common.git import CheckError, git
from ori.common.task_tree import require
from ori.journal import query
from ori.journal import store as journal
from ori.project import sources as projects

from . import journal as private
from . import records, selection, triage, workspace
from .runner import replay

COMMANDS = {
    "audit": ["ori", "audit"],
    "triage": ["ori", "journal", "triage"],
    "fix": ["ori", "audit", "fix"],
}


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


@contextmanager
def lock(folder, *, wait=False, shared=False):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "lock").open("a") as out:
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(out, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CheckError(f"already running: {folder}") from None
        yield


def report_path(folder):
    return folder / "answer.txt"


def round_dir(folder, name, number):
    return folder / (name if number == 1 else f"{name}-{number}")


def rounds(folder, plan, name):
    """Each slot advances through its own timed rounds."""
    paths = [folder / name]
    if plan.get("repeat_until"):
        path = round_dir(folder, name, 2)
        while (path / "job.json").exists():
            paths.append(path)
            path = round_dir(folder, name, len(paths) + 1)
    return paths


def passes(folder, plan, *, reports=False):
    rows = {}
    for name, config in plan["assignments"].items():
        paths = rounds(folder, plan, name)
        step = paths[-1]
        row = {k: config[k] for k in ("role", "executor", "model", "effort")}
        batch = plan.get("group", len(paths))
        row["assignment"] = records.assignment(plan, name, batch).id
        rows[name] = row
        row["status"] = "pending"
        if not (step / "job.json").exists():
            continue
        saved = tasks.saved_job(step / "job.json", lock_folder=paths[0])
        if plan.get("repeat_until"):
            row["round"] = len(paths)
            row["previous_reports"] = []
            history = []
            for path in paths[:-1]:
                history.extend(read(path / "job.json")["history"])
                report = report_path(path)
                previous = dict(report=str(report))
                if reports:
                    previous["answer"] = report.read_bytes().decode()
                row["previous_reports"].append(previous)
            saved["history"] = history + saved.get("history", [])
        job = tasks.report(saved, include_answer=False)
        for key in (
            "status",
            "controller",
            "task",
            "attempts",
            "elapsed_seconds",
            "execution_seconds",
            "coordination_seconds",
            "tokens",
            "usage_incomplete",
            "error",
            "changes",
            "head",
        ):
            if key in job:
                row[key] = job[key]
        if job["status"] == "paused" and saved.get("history"):
            attempt = saved["history"][-1]
            response = attempt.get("result") or attempt.get("response")
            if response:
                row["partial_report"] = response
                if reports:
                    row["answer"] = Path(response).read_bytes().decode()
        if job["status"] == "completed":
            path = report_path(step)
            row["report"] = str(path)
            if reports:
                row["answer"] = path.read_bytes().decode()
    return rows


def parts(plan):
    for name, child in plan["plans"].items():
        yield (
            name,
            dict(
                child,
                id=plan["id"],
                assignments=plan["assignments"],
                started=plan["started"],
                projects=plan["projects"],
                request=plan["request"],
            ),
        )


def group_folder(name, child):
    return workspace.directory(child["repository"], child["kind"], child["id"]) / name


def combined_status(folder, plan, *, reports, brief):
    groups = {
        name: status(group_folder(name, child), plan=child, reports=reports, brief=brief)
        for name, child in parts(plan)
    }
    active = next((name for name, row in groups.items() if row["status"] != "completed"), None)
    current = groups[active] if active else {}
    result = dict(
        kind=plan["kind"],
        id=plan["id"],
        folder=str(folder),
        status=current.get("status", "completed"),
        active=active,
        passes=current.get("passes", {}),
        groups=groups,
        context_only=plan["context_only"],
    )
    if plan["kind"] == "triage":
        for field, keys in (
            ("counts", journal.ASSESSMENTS), ("priorities", journal.PRIORITIES)
        ):
            result[field] = {
                key: sum(group.get(field, {}).get(key, 0) for group in groups.values())
                for key in keys
            }
        for key in ("selected", "remaining", "skipped"):
            result[key] = sum(group.get(key, 0) for group in groups.values())
        if not reports:
            result["group_count"] = len(groups)
            result["groups"] = {active: current} if active else {}
    else:
        result["findings"] = [
            dict(row, id=group["repository"] + ":" + row["id"])
            for group in groups.values() for row in group["findings"]
        ]
    return result


def validate_plan(plan):
    require(
        plan.get("kind") in {"audit", "triage", "fix"}
        and plan.get("projects") and "request" in plan
        and plan.get("assignments") and "started" in plan
        and ("repository" in plan or "plans" in plan)
        and (plan["kind"] != "audit" or "triage" in plan),
        "invalid audit plan",
    )


def status(folder, *, reports=False, brief=False, plan=None):
    plan = plan or read(folder / "run.json")
    validate_plan(plan)
    if "plans" in plan:
        return combined_status(folder, plan, reports=reports, brief=brief)
    rows = passes(folder, plan, reports=reports)
    if plan["kind"] == "audit":
        recorded = records.recorded_rounds(plan["repository"], folder.name)
        for name, row in rows.items():
            if row["status"] != "completed":
                continue
            if recorded.get(name) != row.get("round", 1):
                row.update(status="pending", error="resume to journal the saved report")
            elif investigation.time_left(plan):
                row.update(status="pending")
    states = {p["status"] for p in rows.values()}
    info = {k: plan[k] for k in ("id", "base", "ref", "scope") if k in plan}
    info.update(repository=plan["repository"], context=plan["context"])
    info.update(
        folder=str(folder),
        passes=rows,
        kind=plan["kind"],
    )
    info["status"] = next(
        s for s in ("paused", "running", "waiting", "ready", "pending", "completed") if s in states
    )
    if plan["kind"] == "triage":
        target = folder / next(iter(rows))
        info.update(triage.summary(target, plan, info["status"], reports))
        return info
    if plan["kind"] == "fix":
        info.update(
            targets=len(plan["targets"]),
            context_only=plan["context_only"],
            selected=list(plan["versions"]),
            findings=[],
        )
        if (folder / "delivery.json").exists():
            delivery = read(folder / "delivery.json")
            row = next(iter(rows.values()))
            row["changes"] = delivery.pop("changes")
            row["additional_files"] = sorted(set(row["changes"]) - set(plan["targets"]))
            if "findings" not in delivery:
                info["status"] = "pending"
            info.update(delivery)
        elif info["status"] == "completed":
            info.update(status="undelivered", requested_branch=delivery_branch(folder, plan))
        return info
    return audit_status(folder, plan, info, brief, reports)


def audit_status(folder, plan, info, brief, reports):
    rows = info["passes"]
    info["deadline"] = plan.get("deadline")
    for name, row in rows.items():
        batch = row.get("round", 1)
        target = round_dir(folder, name, batch)
        if row["status"] == "completed" or not (target / "job.json").exists():
            continue
        data, errors = observations(target, plan)
        row["checkpoints"] = len(data)
        if errors:
            row["checkpoint_errors"] = errors
        if data or errors:
            # Import evidence even when its controller disappeared before submission.
            current = dict(plan, earlier_findings=records.earlier_observations(
                plan["repository"], plan["id"], name, batch,
            )) if batch > 1 else plan
            records.record(current, batch, name, data, partial=True, workspace=target)
    if reports:
        info["observations"] = records.results(plan["repository"], folder.name)
    assess = info["status"] == "completed" and plan["triage"] is not None
    stage = triage.audit_stage(folder, plan) if assess else None
    if stage:
        slot = triage.audit_slot(plan)
        row = passes(folder, stage, reports=reports)[slot]
        rows[slot] = row
        detail = triage.summary(folder / slot, stage, row["status"], reports)
        info["triage"] = dict(slot=slot, status=row["status"]) | detail
        info["status"] = info["triage"]["status"]
    if not brief or (assess and not stage):
        items = query.select([], project=plan["repository"], assessment="all",
                             run=plan["id"], titles_only=True, require_run=False)
    if not brief:
        counts = dict.fromkeys(journal.ASSESSMENTS, 0)
        for item in items:
            counts[item["assessment"]] += 1
        info["counts"] = counts
        info["priorities"] = journal.priority_counts(
            item for item in items if item.get("priority")
        )
        if reports:
            info["assessments"] = {
                key: [item["id"] for item in items if item["assessment"] == key]
                for key in journal.ASSESSMENTS
            }
    if assess and not stage:
        # A manual verdict can hide the last pending observation while a
        # controller is publishing its already selected batch under this lock.
        pending = any(not item["version"] for item in items)
        if not pending:
            try:
                with lock(folder, shared=True), ExitStack() as locks:
                    # An auditor may have passed its deadline check before
                    # publishing the next job, even with no visible findings.
                    for name in rows:
                        locks.enter_context(lock(folder / name, shared=True))
                    pending = (folder / triage.audit_slot(plan)).exists() or any(
                        len(rounds(folder, plan, name)) != row.get("round", 1)
                        for name, row in rows.items()
                    )
            except CheckError:
                pending = True
        if pending:
            info.update(status="pending", triage={"status": "pending"})
    return info


def delivery_branch(folder, plan):
    path = folder / "progress.json"
    return read(path).get("branch", plan["branch"]) if path.is_file() else plan["branch"]


def primary_files(target, plan):
    prefix = projects.prefix(plan)
    return {p.removeprefix(prefix) for p in read(target / "before.json") if p.startswith(prefix)}


def observations(target, plan, *, include_prior=False):
    """Recover standalone records even if a model never produced its final report."""
    if plan["kind"] != "fix":
        files = None
        attempts = {row["id"] for row in read(target / "job.json").get("history", [])}

        def validate_observation(key, item):
            nonlocal files
            # A concurrent resume can publish a new attempt during the directory scan.
            if journal.text(item.get("attempt")) and item["attempt"] not in attempts:
                attempts.update(row["id"] for row in read(target / "job.json")["history"])
            require(journal.text(item.get("attempt")) and item["attempt"] in attempts,
                    "unknown audit attempt")
            if files is None:
                files = primary_files(target, plan)
            journal.validate_observation(item, files)

        rows, errors = private.checkpoints(target, validate_observation)
        return [dict(item, checkpoint=key) for key, item in rows.items()], errors

    history = read(target / "job.json")["history"]

    def validate(key, item):
        require(key in plan["versions"] and item.get("id") == key
                and journal.text(item.get("reason")), "expected a selected finding and a reason")
        require(any(row["id"] == item.get("attempt") for row in history),
                "unknown repair attempt")

    rows, errors = private.checkpoints(target, validate)
    return {key: item["reason"] for key, item in rows.items()
            if include_prior or item["attempt"] == history[-1]["id"]}, errors


def persist(target, plan, name, job):
    data, _ = observations(target, plan)
    partial = job["status"] != "completed"
    if not partial or data:
        records.record(plan, plan.get("round", 1), name, data, partial=partial)
    if not partial:
        shutil.rmtree(target / "work", ignore_errors=True)


def validate_checkpoints(target, plan, _answer):
    _, errors = observations(target, plan)
    require(not errors, "correct invalid checkpoints: " + "\n".join(errors))


def step(repos, folder, plan, name, args, stdin):
    if plan["kind"] == "audit" and args.action in ("submit", "resume"):
        # A completed receipt needs no writer. Verify it under the same
        # shared lock as status, leaving all transitions exclusive.
        with lock(folder / name, shared=True):
            paths = rounds(folder, plan, name)
            batch = len(paths)
            recorded = records.recorded_rounds(plan["repository"], plan["id"])
            if recorded.get(name) == batch and not investigation.time_left(plan):
                task = records.assignment(plan, name, batch)
                if args.action == "resume" or args.assignment == task.id:
                    job = read(paths[-1] / "job.json")
                    task.verify_workspace(paths[-1], job)
                    records.verify_completed(task, job)
                    if args.action == "submit":
                        return replay(job, args, stdin)
                    return tasks.report(job)
    # Hold the same lock across the transition, including the next native handoff.
    with lock(folder / name):
        paths = rounds(folder, plan, name)
        if args.action == "submit":
            for batch, prior in enumerate(paths[:-1], 1):
                if records.assignment(plan, name, batch).id == args.assignment:
                    saved = read(prior / "job.json")
                    require(saved["status"] == "completed" and saved["id"] == args.assignment,
                            "stale assignment")
                    return replay(saved, args, stdin)
        while True:
            target = paths[-1]
            current = plan
            if len(paths) > 1:
                earlier = records.earlier_observations(
                    plan["repository"], plan["id"], name, len(paths)
                )
                with report_path(paths[-2]).open() as report:
                    previous = report.read(600).partition("\n\n")[0]
                current = dict(plan, round=len(paths), earlier_findings=earlier, previous=previous)
            result = run_round(repos, target, current, name, args, stdin)
            if result is None:  # Preparation consumed the remaining investigation time.
                return {"status": "completed"}
            if result["status"] != "completed" or not investigation.time_left(plan):
                return result
            paths.append(round_dir(folder, name, len(paths) + 1))
            args = Namespace(action="run")


def run_round(repos, target, plan, name, args, stdin):
    primary = plan["repository"]
    batch = plan.get("group", plan.get("round", 1))
    task = records.assignment(plan, name, batch)
    audit = task.role == "auditor"
    assess = task.role == "assessor"
    repo = projects.repository(repos, primary)
    if (target / "job.json").exists():
        job = read(target / "job.json")
    else:
        require(args.action != "submit", "unknown assignment")
        settings = dict(
            plan["assignments"][name],
            read_only=audit or assess,
            observations=True,
            triage=assess,
            git_series=plan["kind"] == "fix",
            deadline=task.deadline,
        )
        planner = {"auditor": investigation, "assessor": triage, "repair": repair}[task.role]
        prompt = planner.assignment(plan)
        companion = None
        context = plan.get("context", {})
        # Triage and resumed rounds can export older snapshots than the registered tip.
        projects.require_export(primary, repo, plan["base"])
        if context:
            companion = {primary: (repo, plan["base"])}
            for other, sha in context.items():
                source = projects.repository(repos, other)
                projects.require_export(other, source, sha)
                companion[other] = (source, sha)
            settings["edit_root"] = primary
        target.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target) as tmp:
            job = tasks.prepare(
                Path(tmp), settings, repo, plan["base"], prompt, companion=companion
            )
            if plan.get("round", 1) > 1 and not investigation.time_left(plan):
                return None
            if audit:
                known = read(target.parent / "known.json") if plan["known_ids"] else []
                rows = known + plan.get("earlier_findings", [])
                private.write(Path(tmp) / "snapshot.json", query.snapshot_details(primary, rows))
                paths = primary_files(Path(tmp), plan)
                for scope in plan["scope"]:
                    require(
                        any(query.under(p, [scope]) for p in paths),
                        f"no tracked files in scope: {scope}",
                    )
            (target / "observations").mkdir(mode=0o700, exist_ok=True)
            # Without a job receipt this checkout has never been dispatched.
            if (target / "work").exists():
                shutil.rmtree(target / "work")
            for p in Path(tmp).iterdir():
                p.rename(target / p.name)
            job.update(id=task.id, workspace=str(target / "work"))
        tasks.save(target, job)

    def retry(saved):
        if audit:
            persist(target, plan, name, saved)
            return ""
        if assess:
            return "Continue only unfinished items from ori journal list --remaining."
        prior, _ = observations(target, plan, include_prior=True)
        return repair.retry_context(prior)

    def collect(saved):
        if audit:
            persist(target, plan, name, saved)
        elif assess:
            paused = saved["status"] == "paused"
            if paused and saved.get("error"):
                tasks.collect(target, saved, paused=True)
            decisions = selection.decisions(target, plan)
            if decisions:
                records.record(plan, plan["group"], name, decisions, partial=paused)
            if not paused:
                shutil.rmtree(target / "work", ignore_errors=True)

    validate = None
    if audit:
        validate = partial(validate_checkpoints, target, plan)
    elif assess:
        require(selection.path(target).is_file(), "missing triage selection")
        validate = partial(triage.validate, target, plan)
    return task.advance(
        target, job, args, stdin,
        submit=[*COMMANDS[plan["kind"]], "submit", plan["id"]],
        retry=retry, collect=collect, validate_report=validate,
    )


def finish_fix(repo, folder, plan, name, args):
    """Delivery and journal collection are independently replayable without another model call."""
    receipt = folder / "delivery.json"
    target = folder / name
    work = target / "work"
    replay = receipt.exists()
    if replay:
        result = read(receipt)
    else:
        branch = getattr(args, "branch", None)
        if branch:
            save(folder / "progress.json", dict(branch=branch))
        branch = delivery_branch(folder, plan)
        result = series.deliver(repo, work, plan, branch)
        save(receipt, result)
    if "findings" in result:
        return
    closures, errors = observations(target, plan)
    if errors:
        result["checkpoint_errors"] = errors
    current = True
    if closures:
        project = plan["repository"]
        current = (
            projects.registry().get(project) == plan["projects"][project]
            and git(
                repo, "show-ref", "--hash", "--verify", "refs/heads/" + plan["ref"], check=False
            ).stdout.strip()
            == plan["base"]
        )
    actions = records.record(plan, plan.get("group", 1), name, closures, current=current)
    result["findings"] = [
        dict(id=k, action=v, executor=plan["assignments"][name]["executor"])
        for k, v in actions.items()
    ]
    if replay:
        series.recheck(repo, work, plan, result)
    save(receipt, result)
    if "workspace" not in result:
        shutil.rmtree(work, ignore_errors=True)


def advance_audit(folder, plan, args, stdin):
    """Only the controller that freezes a new selection starts its first attempt."""
    repos = plan["projects"]
    slot = triage.audit_slot(plan)
    stage = triage.audit_stage(folder, plan)
    if stage and (args.action != "submit"
                  or args.assignment == records.assignment(stage, slot, 1).id):
        # A restored auditor workspace must still match the completed
        # assignment that supplied the frozen assessment.
        completed = records.recorded_rounds(plan["repository"], plan["id"])
        for name in plan["assignments"]:
            paths = rounds(folder, plan, name)
            require(completed.get(name) == len(paths), "missing completed audit round")
            task = records.assignment(plan, name, len(paths))
            job = read(paths[-1] / "job.json")
            task.verify_workspace(paths[-1], job)
            records.verify_completed(task, job)
        step(repos, folder, stage, slot, args, stdin)
        return status(folder, plan=plan)

    state = advance_one(repos, folder, plan, args, stdin)
    if "triage" not in state or slot in state["passes"]:
        return state
    # A timed slot can still be installing its next round while the
    # previous receipt looks complete. Recheck after all transitions.
    with lock(folder, wait=True), ExitStack() as locks:
        for name in plan["assignments"]:
            locks.enter_context(lock(folder / name, wait=True))
        current = status(folder, plan=plan, brief=True)
        start = (current.get("triage", {}).get("status") == "pending"
                 and slot not in current["passes"] and triage.freeze(folder, plan))
    if start:
        stage = triage.audit_stage(folder, plan)
        step(repos, folder, stage, slot, Namespace(action="run"), stdin)
    return status(folder, plan=plan)


def advance(folder, args, stdin):
    plan = read(folder / "run.json")
    validate_plan(plan)
    repos = plan["projects"]
    if plan["kind"] == "audit" and plan["triage"] is not None:
        return advance_audit(folder, plan, args, stdin)
    if "plans" not in plan:
        return advance_one(repos, folder, plan, args, stdin)
    # Each group owns its own progress, workspace and result branch. One parent
    # ID routes native handoffs and pins the selection across interruptions.
    with lock(folder):
        for name, child in parts(plan):
            target = group_folder(name, child)
            state = status(target, plan=child, brief=True)
            if state["status"] == "completed":
                if args.action == "submit" and any(
                    row["assignment"] == args.assignment for row in state["passes"].values()
                ):
                    advance_one(repos, target, child, args, stdin)
                    return status(folder, brief=True)
                continue
            result = advance_one(repos, target, child, args, stdin)
            if result["status"] != "completed":
                if plan["kind"] == "triage":
                    # Hand off only the active batch. Full status includes all decisions.
                    return dict(
                        id=plan["id"], kind="triage", folder=str(folder), active=name,
                        status=result["status"], passes=result["passes"], groups={name: result},
                    )
                return status(folder, brief=True)
            args = Namespace(action="run")
        require(args.action != "submit", "stale or unknown native assignment")
    return status(folder)


def advance_one(repos, folder, plan, args, stdin):
    def dispatch(name):
        job = step(repos, folder, plan, name, args, stdin)
        if plan["kind"] == "fix" and job["status"] == "completed":
            repo = projects.repository(repos, plan["repository"])
            with lock(folder, wait=True):
                finish_fix(repo, folder, plan, name, args)
        elif job["status"] == "waiting" and len(plan["assignments"]) > 1:
            print(json.dumps(dict(id=plan["id"], task=job["task"])), file=sys.stderr, flush=True)

    if args.action == "submit":
        slot = next((name for name, config in plan["assignments"].items()
                     if config["executor"] == "native"
                     and args.assignment.startswith(f"{plan['id']}:{name}:")), None)
        require(slot, "stale or unknown native assignment")
        dispatch(slot)
    else:
        print(f"{plan['kind']} {plan['id']} ({plan['repository']})", file=sys.stderr, flush=True)
        # Issue every native handoff before waiting for any foreground CLI.
        errors = []

        def advance_slot(slot):
            try:
                dispatch(slot)
            except Exception as exc:
                if len(plan["assignments"]) == 1:
                    raise
                return f"{slot}: {exc}"

        commands = []
        for slot, config in plan["assignments"].items():
            if config["executor"] == "native":
                errors.append(advance_slot(slot))
            else:
                commands.append(slot)
        if len(commands) == 1:
            errors.append(advance_slot(commands[0]))
        elif commands:
            # Each timed slot needs a worker for its entire series of rounds.
            with ThreadPoolExecutor(max_workers=len(commands)) as pool:
                errors.extend(pool.map(advance_slot, commands))
        require(not any(errors), "\n".join(filter(None, errors)))
    return status(folder, plan=plan)
