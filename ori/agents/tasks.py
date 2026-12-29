"""Execute and measure attempts in a private, revision-pinned workspace."""

import fcntl
import hashlib
import json
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ori.agents import execution
from ori.common.git import git
from ori.common.task_tree import manifest, require, snapshot

# Bound the job index and the context sent on a retry, never the delivered answer.
SAVED_PREFIX = 2000


def save(folder, job):
    job["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if len(job.get("answer", "")) > SAVED_PREFIX:
        raw = job["answer"].encode()
        job = dict(
            job,
            answer=job["answer"][:SAVED_PREFIX],
            truncated=True,
            answer_bytes=len(raw),
            answer_sha256=hashlib.sha256(raw).hexdigest(),
        )
    temp = folder / "job.tmp"
    temp.write_text(json.dumps(job, indent=2))
    temp.replace(folder / "job.json")


def report(job, *, include_answer=True):
    """Keep attempt details private and total only counters actually reported."""
    result = job.copy()
    if result.get("status") != "completed":
        result.pop("patch", None)
    history = result.pop("history", [])
    size = result.pop("answer_bytes", None)
    digest = result.pop("answer_sha256", None)
    if not include_answer:
        result.pop("answer", None)
    elif "answer" in result:
        prefix = result["answer"]
        require(isinstance(result.get("truncated"), bool), "missing answer completeness flag")
        if result["truncated"]:
            require(result.get("result"), "missing saved answer for " + job["id"])
            raw = Path(result["result"]).read_bytes()
            require(
                raw.startswith(prefix.encode())
                and raw != prefix.encode()
                and size == len(raw)
                and digest == hashlib.sha256(raw).hexdigest(),
                "incomplete or inconsistent saved answer for " + job["id"],
            )
            result["answer"] = raw.decode()
        result["truncated"] = False
    if not history:
        return result
    counts = Counter()
    elapsed_times = []
    execution_times = []
    incomplete = False
    for attempt in history:
        usage = attempt.get("usage", {})
        tokens = usage.get("tokens")
        if execution.valid_tokens(tokens):
            counts.update(tokens)
        else:
            incomplete = True
        if "seconds" in attempt:
            elapsed_times.append(attempt["seconds"])
        if "execution_seconds" in usage:
            execution_times.append(usage["execution_seconds"])
    # Never charge an unmeasured retry or handoff to coordination.
    measured = len(execution_times) == len(history)
    elapsed = sum(elapsed_times) if len(elapsed_times) == len(history) else None
    runtime = sum(execution_times)
    result.update(
        attempts=len(history),
        elapsed_seconds=round(elapsed, 3) if elapsed is not None else None,
        execution_seconds=round(runtime, 3) if measured else None,
        coordination_seconds=(round(max(0, elapsed - runtime), 3)
                              if measured and elapsed is not None else None),
        tokens=dict(counts),
        usage_incomplete=incomplete,
    )
    return result


def saved_job(path, *, lock_folder=None):
    """Report the local controller independently of any external executor."""
    job = json.loads(path.read_text())
    if job.get("status") == "running":
        with ((lock_folder or path.parent) / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                job["controller"] = "active"
            else:
                job = json.loads(path.read_text())
                if job.get("status") == "running":
                    job["controller"] = "missing"
    return job


def prepare(folder, settings, repo, base, prompt, *, companion=None):
    """Create one isolated task with an already resolved model and source revision."""
    root = folder / "work"
    repos = snapshot(repo, base, root, companion=companion)
    settings = dict(settings, repositories=repos)
    (folder / "prompt.txt").write_bytes(prompt.encode())
    if settings.get("git_series"):
        primary = root / settings.get("edit_root", ".")
        for key in ("user.name", "user.email"):
            value = git(repo, "config", "--get", key, check=False).stdout.strip()
            if value:
                git(primary, "config", key, value)
    else:
        (folder / "before.json").write_text(json.dumps(manifest(root, repos)))
    return dict(
        id=folder.name,
        repository=str(repo) if repo else None,
        base=base,
        snapshot=repos.get("."),
        mode="read-only" if settings["read_only"] else "edit",
        settings=settings,
        workspace=str(root),
        status="ready",
    )


def collect(folder, job, paused):
    root = folder / "work"
    before = json.loads((folder / "before.json").read_text())
    repos = job["settings"].get("repositories")
    after = manifest(root, repos)
    paths = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    if job["mode"] == "read-only":
        require(not paths, f"read-only task changed files: {paths[:5]}")
    elif paths and not paused:
        for sub in (repos or {}).keys() - {"."}:
            require(
                not any(p.startswith(sub + "/") for p in paths),
                f"submodule edits require a separate task in {sub}",
            )
        # Rebuild the private index from the final files, including reverted staged edits.
        base = job["snapshot"]
        git(root, "read-tree", base)
        git(root, "add", "-f", "-A", "--", ".")
        patch = folder / "result.patch"
        with patch.open("wb") as stream:
            subprocess.run(
                [
                    "git",
                    "diff",
                    "--cached",
                    "--binary",
                    "--no-ext-diff",
                    "--no-textconv",
                    base,
                    "--",
                ],
                cwd=root,
                stdout=stream,
                check=True,
            )
        job["patch"] = str(patch)
    return paths


def finish(folder, job, status, usage, *, answer=None, error=None):
    attempt = job["history"][-1]
    attempt.update(status=status, seconds=max(0, time.time() - attempt["started"]), usage=usage)
    job.pop("task", None)
    job.update(status=status, usage=usage)
    if answer is not None:
        result = folder / "answer.txt"
        if status == "paused":
            result = folder / attempt["id"] / "answer.txt"
        result.write_bytes(answer.encode())
        job.update(answer=answer, truncated=False, result=str(result))
        attempt["result"] = str(result)
    if error is not None:
        attempt["error"] = job["error"] = error
    save(folder, job)
    return report(job)


def begin(folder, job):
    root = folder / "work"
    prompt = (folder / "prompt.txt").read_bytes().decode()
    history = job.setdefault("history", [])
    if job["status"] != "ready":
        if job["mode"] == "read-only":
            require(
                manifest(root, job["settings"].get("repositories"))
                == json.loads((folder / "before.json").read_text()),
                "read-only checkout changed, start a new job",
            )
        prompt += "\nContinue the interrupted task from the current files."
        if "answer" in job:
            prompt += "\nPrevious partial response:\n" + job["answer"]
        require(history, "missing job attempt history")
        if job["status"] == "running":
            # We hold the job lock. A prior CLI writer exited without a receipt.
            previous = history[-1]
            previous["status"] = "interrupted"
            saved = folder / previous["id"]
            usage = saved / "executor/usage.json"
            if usage.is_file():
                previous["usage"] = json.loads(usage.read_bytes())
            response = saved / "response.txt"
            if response.is_file():
                previous["response"] = str(response)
    for field in (
        "error",
        "answer",
        "truncated",
        "answer_bytes",
        "answer_sha256",
        "result",
        "usage",
        "changes",
        "head",
        "patch",
    ):
        job.pop(field, None)
    attempt = uuid.uuid4().hex
    history.append(dict(id=attempt, started=time.time()))
    job["status"] = "running"
    save(folder, job)
    print(f"task {job['id']}", file=sys.stderr, flush=True)
    return prompt, folder / attempt / "executor"


def run(folder, job, args, stdin, *, submit, validate_report=None, retry_context="",
        on_start=None, on_finish=None):
    series = job["settings"].get("git_series")
    submitting = args.action == "submit"
    if submitting:
        # A stale receipt must not change the current assignment.
        answer, usage = execution.native_result(job, args, stdin.read())
        if args.execution_seconds is not None:
            require(
                0 <= args.execution_seconds <= time.time() - job["history"][-1]["started"],
                "execution seconds must be within the current attempt",
            )
            usage["execution_seconds"] = args.execution_seconds
    elif job["status"] in ("waiting", "completed"):
        return report(job)
    else:
        previous_error = job.get("error")
        prompt, log = begin(folder, job)
        if on_start:
            prompt = on_start(job, prompt)
        if (series or validate_report) and previous_error:
            prompt += "\nPrevious attempt failed. Address this diagnostic:\n" + previous_error[:500]
        if retry_context:
            prompt += "\n" + retry_context
        usage = {}
    try:
        if not submitting:
            if job["settings"]["executor"] == "native":
                task = execution.native_task(folder / "work", prompt, log, job["settings"], submit)
                job.update(status="waiting", task=task)
                save(folder, job)
                return report(job)
            answer, usage = execution.invoke(folder / "work", prompt, log, job["settings"])
        if on_finish:
            on_finish(job)
        if submitting or series or validate_report:
            attempt = job["history"][-1]
            raw = folder / attempt["id"] / "response.txt"
            raw.parent.mkdir(exist_ok=True)
            raw.write_bytes(answer.encode())
            attempt["response"] = str(raw)
        paused = submitting and args.paused
        if not series:
            job["changes"] = collect(folder, job, paused)
        if validate_report and not paused:
            validate_report(answer)
    except (Exception, KeyboardInterrupt) as exc:
        finish(folder, job, "paused", usage, error=str(exc) or "interrupted")
        raise
    # A receipt write failure must leave the last durable attempt replayable.
    return finish(folder, job, "paused" if paused else "completed", usage, answer=answer)
