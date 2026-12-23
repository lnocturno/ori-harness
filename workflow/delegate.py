"""One private job per delegation, independent of the audit journal."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import execution
from git_ops import CheckBlocked, CheckError, git
from task_tree import manifest, require, snapshot

# Bound the job index and the context sent on a retry, never the delivered answer.
SAVED_PREFIX = 2000


def chat_request(data, executor):
    """Accept a complete CLI invocation or the content array from Desktop."""
    if data.lstrip(" \t").startswith(("$ori-delegate", "[$ori-delegate]")):
        text = data
    else:
        text = message_text(json.loads(data))
    # Strip exactly the invocation and its separator. Preserve all task whitespace.
    prefix = re.match(
        r"[ \t]*(?:\$ori-delegate|\[\$ori-delegate\]\([^\r\n)]*\))"
        r"(?:[ \t]+(kimi|native)(?=\s|$))?(?:\r?\n|[ \t]|$)",
        text,
    )
    require(prefix, "expected an explicit $ori-delegate invocation")
    require(not prefix[1] or prefix[1] == executor, "delegated executor differs from invocation")
    task = text[prefix.end() :]
    require(
        not re.fullmatch(r"(?:status|resume)(?:\s+.*)?", task.strip(), re.S),
        "use the status or resume command directly",
    )
    return task


def message_text(parts):
    if isinstance(parts, list):
        # Some clients include a skill reference alongside the visible text.
        parts = [
            part
            for part in parts
            if not (
                isinstance(part, dict)
                and part.get("type") == "skill"
                and part.get("name") == "ori-delegate"
            )
        ]
    require(
        isinstance(parts, list)
        and len(parts) == 1
        and isinstance(parts[0], dict)
        and parts[0].get("type") == "text"
        and not parts[0].get("truncated")
        and isinstance(parts[0].get("text"), str),
        "expected one complete text message for delegation",
    )
    return parts[0]["text"]


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run", help="read a task on stdin")
    execution.arguments(run)
    run.add_argument(
        "--chat",
        action="store_true",
        help="read a complete $ori-delegate invocation or a Codex content array",
    )
    source = run.add_mutually_exclusive_group()
    source.add_argument("--ref", default="HEAD")
    source.add_argument("--no-repo", action="store_true")
    run.add_argument("--mode", choices=("read-only", "edit"), default="read-only")
    status = commands.add_parser("status", help="list open jobs or show a single job")
    selection = status.add_mutually_exclusive_group()
    selection.add_argument("id", nargs="?")
    selection.add_argument("--all", action="store_true", help="include completed jobs")
    resume = commands.add_parser("resume", help="continue on the saved snapshot")
    resume.add_argument("id")
    submit = commands.add_parser("submit", help="read a native agent's response on stdin")
    submit.add_argument("id")
    execution.submission(submit)
    for sub in (run, status, resume, submit):
        sub.add_argument(
            "--compact", action="store_true", help="omit metadata, keep the full answer"
        )
    args = parser.parse_args(argv)
    if args.action == "run":
        execution.configure(args, "delegate")
    return args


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
    elapsed = 0
    execution_times = []
    incomplete = False
    for attempt in history:
        usage = attempt.get("usage", {})
        tokens = usage.get("tokens")
        if execution.valid_tokens(tokens):
            counts.update(tokens)
        else:
            incomplete = True
        elapsed += attempt.get("seconds", 0)
        if "execution_seconds" in usage:
            execution_times.append(usage["execution_seconds"])
    # Never charge an unmeasured retry or handoff to coordination.
    measured = len(execution_times) == len(history)
    runtime = sum(execution_times)
    result.update(
        attempts=len(history),
        elapsed_seconds=round(elapsed, 3),
        execution_seconds=round(runtime, 3) if measured else None,
        coordination_seconds=round(max(0, elapsed - runtime), 3) if measured else None,
        tokens=dict(counts),
        usage_incomplete=incomplete,
    )
    return result


def compact(job):
    """Reduce only the metadata. Keep a file pointer for large tool outputs."""
    settings = job["settings"]
    result = dict(
        id=job["id"], status=job["status"], model=settings["model"], effort=settings["effort"]
    )
    for key in ("error", "task"):
        if key in job:
            result[key] = job[key]
    if job["status"] == "completed" and "patch" in job:
        result["patch"] = job["patch"]
        if job.get("base"):
            result["base"] = job["base"]
    if "answer" in job:
        if len(job["answer"]) > SAVED_PREFIX:
            result["result"] = job["result"]
        result["answer"] = job["answer"]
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


def overview(directory, include_completed):
    jobs = []
    for path in directory.glob("*/job.json"):
        if not re.fullmatch("[a-f0-9]{12}", path.parent.name):
            continue
        try:
            job = report(saved_job(path), include_answer=False)
            if job["status"] == "completed" and not include_completed:
                continue
            keys = (
                "id",
                "status",
                "controller",
                "updated",
                "mode",
                "repository",
                "base",
                "attempts",
                "elapsed_seconds",
                "execution_seconds",
                "coordination_seconds",
                "tokens",
                "usage_incomplete",
            )
            item = {key: job[key] for key in keys if key in job}
            settings = job["settings"]
            item.update(
                executor=settings["profile"],
                model=settings["model"],
                effort=settings["effort"],
            )
            jobs.append(item)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            jobs.append(dict(id=path.parent.name, status="unreadable"))
    return sorted(jobs, key=lambda item: item.get("updated", ""), reverse=True)


def start(folder, args, text, settings):
    read_only = args.mode == "read-only"
    settings["read_only"] = read_only
    repo = base = None
    if not args.no_repo:
        repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.rstrip("\n"))
        base = git(
            repo,
            "--no-lazy-fetch",
            "rev-parse",
            "--verify",
            "--end-of-options",
            args.ref + "^{commit}",
        ).stdout.strip()
    boundary = (
        "Do not modify files."
        if read_only
        else "Leave edits in this checkout only. Use submodules for context only."
    )
    source = f"Source revision {base}. " if base else ""
    prompt = (
        f"{source}Work locally in the supplied directory. {boundary} "
        "Follow applicable repository instructions. Do not commit, publish or delegate further. "
        "Answer the user directly in their requested language and format. "
        "Mention unfinished work.\n\nUser request:\n" + text
    )
    (folder / "request.txt").write_bytes(text.encode())
    return prepare(folder, settings, repo, base, prompt)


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
        base = job.get("snapshot", "audit-base")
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
            history[-1]["status"] = "interrupted"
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
    print(f"delegation {job['id']}", file=sys.stderr, flush=True)
    return prompt, folder / attempt / "executor"


def run(folder, job, args, stdin, *, validate_report=None, retry_context=""):
    series = job["settings"].get("git_series")
    submitting = args.action == "submit"
    if submitting:
        # A stale receipt must not change the current assignment.
        answer, usage = execution.native_result(job.get("task"), args, stdin.read())
        if args.execution_seconds is not None:
            require(
                job.get("history")
                and 0 <= args.execution_seconds <= time.time() - job["history"][-1]["started"],
                "execution seconds must be within the current attempt",
            )
            usage["execution_seconds"] = args.execution_seconds
        if "history" not in job:  # Existing waiting job from before attempt accounting.
            job["history"] = [dict(id=args.attempt, started=time.time())]
    elif job["status"] in ("waiting", "completed"):
        return report(job)
    else:
        previous_error = job.get("error")
        prompt, log = begin(folder, job)
        if (series or validate_report) and previous_error:
            prompt += "\nPrevious attempt failed. Address this diagnostic:\n" + previous_error[:500]
        if retry_context:
            prompt += "\n" + retry_context
        usage = {}
    try:
        if not submitting:
            answer, usage = execution.invoke(folder / "work", prompt, log, job["settings"])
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
        return finish(folder, job, "paused" if paused else "completed", usage, answer=answer)
    except execution.Handoff as request:
        job.update(status="waiting", task=request.args[0])
        save(folder, job)
        return report(job)
    except (Exception, KeyboardInterrupt) as exc:
        finish(folder, job, "paused", usage, error=str(exc) or "interrupted")
        raise


def dispatch(args, stdin):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = state.resolve() / "ori-delegate"
    if args.action == "status" and args.id is None:
        return overview(directory, args.all)
    identity = uuid.uuid4().hex[:12] if args.action == "run" else args.id
    require(re.fullmatch("[a-f0-9]{12}", identity), "invalid job ID")
    folder = directory / identity
    if args.action == "run":
        text = stdin.read()
        if args.chat:
            text = chat_request(text, args.executor)
        require(text.strip(), "provide a task on stdin")
        require("\x00" not in text, "expected a text task without NUL characters")
        settings = execution.settings(args)
        folder.mkdir(parents=True, mode=0o700)
    if args.action == "status":
        return report(saved_job(folder / "job.json"))
    with (folder / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CheckError(f"delegation {identity} is already running") from None
        if args.action == "run":
            job = start(folder, args, text, settings)
        else:
            job = json.loads((folder / "job.json").read_text())
        return run(folder, job, args, stdin)


def main(argv):
    try:
        args = options(argv)
        if args.action in ("run", "submit") and hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", newline="")
        result = dispatch(args, sys.stdin)
        if args.compact or getattr(args, "chat", False):
            if isinstance(result, dict):
                result = compact(result)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (CheckBlocked, CheckError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
