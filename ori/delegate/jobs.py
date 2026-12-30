"""One private job per delegation, independent of the audit journal."""

import fcntl
import json
import re
import uuid

import ori.storage.paths as storage
from ori.agents import execution, tasks
from ori.common.git import CheckError, resolve_revision
from ori.common.task_tree import require
from ori.project import selection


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
        if len(job["answer"]) > tasks.SAVED_PREFIX:
            result["result"] = job["result"]
        result["answer"] = job["answer"]
    return result


def overview(directory, include_completed):
    jobs = []
    try:
        folders = list(directory.iterdir())
    except FileNotFoundError:
        return []
    for folder in folders:
        if not re.fullmatch("[a-f0-9]{12}", folder.name):
            continue
        try:
            if not storage.directory(folder):
                continue
            job = tasks.report(tasks.saved_job(folder / "job.json"), include_answer=False)
            if job.get("id") != folder.name:
                raise ValueError("job ID does not match its directory")
            if job["status"] == "completed" and not include_completed:
                continue
            if "updated" in job and not isinstance(job["updated"], str):
                raise ValueError("invalid job timestamp")
            if job.get("repository") is not None and not isinstance(job["repository"], str):
                raise ValueError("invalid job repository")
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
            # Even finite attempt times can overflow when totaled. Keep the index valid JSON.
            json.dumps(item, allow_nan=False)
            jobs.append(item)
        except FileNotFoundError:
            # A new workspace can exist before its first receipt.
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            jobs.append(dict(id=folder.name, status="unreadable"))
    return sorted(jobs, key=lambda item: item.get("updated", ""), reverse=True)


def start(folder, args, text, settings, repo, base):
    read_only = args.mode == "read-only"
    settings["read_only"] = read_only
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
    return tasks.prepare(folder, settings, repo, base, prompt)


def job_root():
    return storage.state() / "delegate"


def dispatch(args, stdin):
    if args.action == "run":
        require(not args.no_repo or args.ref is None, "--no-repo excludes --ref")
        execution.configure(args, "delegate")
    directory = job_root()
    if args.action == "status" and args.id is None:
        return overview(directory, args.all)
    identity = uuid.uuid4().hex[:12] if args.action == "run" else args.id
    require(re.fullmatch("[a-f0-9]{12}", identity), "invalid job ID")
    folder = directory / identity
    if args.action == "run":
        text = stdin.read()
        if args.chat:
            from ori.agents.codex.chat import chat_request

            text = chat_request(text, args.executor)
        require(text.strip(), "provide a task on stdin")
        require("\x00" not in text, "expected a text task without NUL characters")
        settings = execution.settings(args)
        repo = base = None
        if not args.no_repo:
            repo = selection.checkout(args)
            base = resolve_revision(repo, "HEAD" if args.ref is None else args.ref)
        folder.mkdir(parents=True, mode=0o700)
    if args.action == "status":
        return tasks.report(tasks.saved_job(folder / "job.json"))
    with (folder / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CheckError(f"delegation {identity} is already running") from None
        if args.action == "run":
            job = start(folder, args, text, settings, repo, base)
        else:
            job = json.loads((folder / "job.json").read_text())
        submit = ["ori", "delegate", "submit", identity, "--compact"]
        return tasks.run(folder, job, args, stdin, submit=submit)
