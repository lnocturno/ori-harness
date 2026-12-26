"""Run a pinned executor in a private task workspace."""

import json
import os
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

from ori.agents import EXECUTORS, cli_executor
from ori.common.git import CheckError
from ori.common.task_tree import require


def configure(args, kind):
    """Resolve workstation preferences once, before creating a job or plan."""
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = home / "ori-harness/execution.toml"
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        config = {}
    workflows = {"delegate", "audit", "triage", "fix"}
    unknown = config.keys() - workflows - set(EXECUTORS)
    require(not unknown, f"{path}: unknown settings {sorted(unknown)}")
    for key in workflows & config.keys():
        require(
            config[key] in EXECUTORS, f"{path}: expected {' or '.join(EXECUTORS)} for {key}"
        )
    for name in EXECUTORS:
        options = config.get(name, {})
        require(
            isinstance(options, dict) and not options.keys() - {"model", "effort"}
            and all(isinstance(v, str) and v.strip() for v in options.values()),
            f"{path}: expected optional model and effort strings in [{name}]",
        )
    args.preferences = config
    if args.executor is None:
        args.executor = config.get(kind, "native")
    if kind == "audit" and args.triage is None:
        args.triage = config.get("triage", "native")


def write_prompt(folder, prompt):
    folder.mkdir(mode=0o700, parents=True)
    path = folder / "prompt.txt"
    path.write_text(prompt)
    return path


def native_task(root, prompt, folder, settings, submit):
    """Prepare a fresh child and route its reply to the owning run."""
    from ori.agents import codex

    path = write_prompt(folder, prompt)
    attempt = folder.parent.name
    model, effort = settings["model"], settings["effort"]
    return dict(
        attempt=attempt,
        workspace=str(root),
        prompt=str(path),
        dispatch=codex.native_dispatch(attempt, model, effort),
        submit=[*submit, "--attempt", attempt, "--model", model, "--effort", effort],
    )


def invoke(root, prompt, folder, settings):
    """Retain private logs outside the source tree, including interrupted requests."""
    model, effort = settings["model"], settings["effort"]
    write_prompt(folder, prompt)
    output = folder / "output.jsonl"
    executable = settings["executor"]
    cli = cli_executor(executable)
    if cli:
        command, stdin, read_response = cli.prepare(root, prompt, folder, settings)
    else:
        require(os.path.isabs(executable), f"unknown executor {executable}")
        command = [executable, "--model", model, "--effort", effort]
        stdin = prompt
    timeout = settings["timeout"]
    if settings.get("deadline"):
        # Allow a minute for the final report, including on an overdue resume.
        remaining = max(0, settings["deadline"] - time.time()) + 60
        timeout = remaining if timeout is None else min(timeout, remaining)
    try:
        with output.open("w") as out, (folder / "stderr.log").open("w") as err:
            started = time.monotonic()
            result = subprocess.run(
                command,
                input=stdin,
                text=True,
                cwd=root,
                stdout=out,
                stderr=err,
                timeout=timeout,
            )
            seconds = time.monotonic() - started
    except subprocess.TimeoutExpired:
        # TimeoutExpired includes the entire command, potentially including the prompt.
        raise CheckError(f"executor timed out after {timeout:g}s, see {folder}") from None
    if result.returncode:
        raise CheckError(f"executor exited {result.returncode}, see {folder}")
    if cli:
        answer, usage = read_response(output)
    else:
        envelope = json.loads(output.read_text())
        require(isinstance(envelope, dict), f"expected a JSON object in {output}")
        if (envelope.get("model"), envelope.get("effort")) != (model, effort):
            raise CheckError("executor returned unexpected model or effort")
        answer = envelope.get("answer")
        usage = {k: envelope[k] for k in ("model", "effort", "tokens") if k in envelope}
    usage["execution_seconds"] = seconds
    usage_tmp = folder / "usage.tmp"
    usage_tmp.write_text(json.dumps(usage, indent=2))
    usage_tmp.replace(folder / "usage.json")
    if not isinstance(answer, str) or not answer.strip():
        raise CheckError(f"missing task response in {folder}")
    return answer, usage


def arguments(parser):
    parser.add_argument("--executor", help=", ".join(EXECUTORS) + " or a trusted executable")
    parser.add_argument("--model", help="override the caller model or configured executor model")
    parser.add_argument("--effort", help="override the requested reasoning effort")
    parser.add_argument("--timeout", type=int, default=2400, help="seconds per CLI attempt")


def settings(args, *, resolve=True):
    """Resolve a concrete model for execution and allow offline planning."""
    require(args.timeout is None or args.timeout > 0, "positive timeout required")
    executor = profile = args.executor
    if executor in EXECUTORS:
        preferences = args.preferences.get(executor, {})
        model = args.model if args.model is not None else preferences.get("model")
        effort = args.effort if args.effort is not None else preferences.get("effort")
        if executor == "native":
            from ori.agents import codex

            if model is None:
                model = os.environ.get("ORI_CALLER_MODEL")
            if effort is None:
                effort = os.environ.get("ORI_CALLER_EFFORT")
            model, effort = codex.native_settings(model, effort, resolve=resolve)
            require(not resolve or model, "set ORI_CALLER_MODEL or pass --model for native work")
        else:
            model, effort = cli_executor(executor).settings(model, effort, resolve=resolve)
    else:
        require(args.model and args.effort, "a CLI adapter requires --model and --effort")
        path = shutil.which(executor)
        require(path, f"cannot find executable adapter {executor}")
        executor = os.path.abspath(path)
        profile = "custom"
        model, effort = args.model, args.effort
    require((model is None or model.strip()) and effort.strip(), "empty model or effort")
    return dict(
        profile=profile,
        executor=executor,
        model=model,
        effort=effort,
        timeout=args.timeout,
    )


def submission(parser):
    for name in ("attempt", "agent", "model", "effort"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--paused", action="store_true", help="save a partial native response")
    parser.add_argument("--tokens", type=json.loads, help="known agent token counters as JSON")
    parser.add_argument(
        "--execution-seconds", type=float, help="measured duration of this native attempt"
    )


def valid_tokens(counts):
    return (
        isinstance(counts, dict)
        and bool(counts)
        and all(key and type(n) is int and n >= 0 for key, n in counts.items())
    )


def native_result(job, args, answer):
    require(
        job["status"] == "waiting"
        and job.get("history")
        and job["history"][-1]["id"] == args.attempt == job["task"]["attempt"],
        "stale or unknown assignment",
    )
    settings = job["settings"]
    require(
        (args.model, args.effort) == (settings["model"], settings["effort"]),
        "unexpected native model or effort",
    )
    require(args.agent.strip() and answer.strip(), "missing agent or response")
    usage = dict(
        agent=args.agent,
        model=args.model,
        effort=args.effort,
        evidence="coordinator",
        attempt=args.attempt,
    )
    if args.tokens is not None:
        require(valid_tokens(args.tokens), "expected nonnegative integer token counters")
        usage["tokens"] = args.tokens
    return answer, usage
