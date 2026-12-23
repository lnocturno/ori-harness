"""Run a pinned executor in a private task workspace."""

import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from collections import Counter
from pathlib import Path

from git_ops import CheckError
from task_tree import require

EXECUTORS = ("native", "kimi")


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
        require(config[key] in EXECUTORS, f"{path}: expected native or kimi for {key}")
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


def kimi_home():
    return Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code").resolve()


def latest_kimi(home):
    """Prefer the newest standard Kimi Code release, then Pro within a release."""
    config = tomllib.loads((home / "config.toml").read_text())
    releases = {}
    for alias, spec in config.get("models", {}).items():
        match = re.fullmatch(r"kimi-code/k(\d+(?:\.\d+)*)(-pro)?", alias)
        if not match or spec.get("model") != alias.split("/")[1]:
            continue
        if spec.get("provider") != "managed:kimi-code":
            continue
        version = tuple(int(part) for part in match[1].split("."))
        releases[alias] = (version, bool(match[2]))
    require(releases, "no versioned standard Kimi Code models configured, specify --model")
    return max(releases, key=releases.get)


def kimi_settings(home, model, effort):
    config = tomllib.loads((home / "config.toml").read_text())
    spec = config.get("models", {}).get(model)
    if not spec:
        raise CheckError(f"unknown Kimi model alias {model}")
    if "support_efforts" in spec and effort not in spec["support_efforts"]:
        raise CheckError(f"Kimi model {model} does not support effort {effort}")
    thinking = config.get("thinking", {})
    effective = thinking.get("effort") or spec.get("default_effort")
    if thinking.get("enabled") is False or effective != effort:
        raise CheckError(f"enable Kimi thinking with effort {effort} before starting the task")


def kimi_response(log, home, model, effort):
    answer = session = None
    with log.open() as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("role") == "assistant" and event.get("content"):
                answer = event["content"]
            if event.get("type") == "session.resume_hint":
                session = event.get("session_id")
    if not answer or not re.fullmatch(r"session_[a-zA-Z0-9_-]+", session or ""):
        raise CheckError(f"missing Kimi response or session in {log}")
    wires = list((home / "sessions").glob(f"*/{session}/agents/main/wire.jsonl"))
    if len(wires) != 1:
        raise CheckError(f"missing or ambiguous Kimi usage evidence for {session}")
    bound = requests = 0
    tokens = Counter()
    with wires[0].open() as stream:
        for line in stream:
            row = json.loads(line)
            if row["type"] == "profile.bind":
                if (row.get("modelAlias"), row.get("thinkingEffort")) != (model, effort):
                    raise CheckError(f"unexpected Kimi model or thinking effort in {session}")
                bound += 1
            if row["type"] == "usage.record":
                if row.get("model") != model:
                    raise CheckError(f"unexpected billed model in {session}")
                requests += 1
                tokens.update(row["usage"])
    if not bound or not requests:
        raise CheckError(f"unverified Kimi model or usage in {session}")
    if isinstance(answer, list):
        answer = "".join(v["text"] for v in answer if v.get("type") == "text")
    return answer, dict(
        session=session, model=model, effort=effort, requests=requests, tokens=dict(tokens)
    )


def invoke(root, prompt, folder, settings):
    """Retain private logs outside the source tree, including interrupted requests."""
    model, effort = settings["model"], settings["effort"]
    folder.mkdir(mode=0o700, parents=True)
    (folder / "prompt.txt").write_text(prompt)
    output = folder / "output.jsonl"
    executable = settings["executor"]
    if executable == "native":
        raise Handoff(
            dict(
                workspace=str(root),
                prompt=str(folder / "prompt.txt"),
                model=model,
                effort=effort,
                attempt=folder.parent.name,
            )
        )
    if executable == "kimi":
        home = kimi_home()
        kimi_settings(home, model, effort)
        # Only Kimi passes the task as an argument. Other CLIs always get the full stdin.
        mounts = []
        if settings.get("observations"):
            output_dir = str(root.parent / "observations")
            mounts.extend(["--bind", output_dir, output_dir])
        if not settings.get("read_only"):
            for path in settings.get("repositories", {".": None}):
                protected = root / path
                if path == settings.get("edit_root", "."):
                    if settings.get("git_series"):
                        continue
                    protected /= ".git"
                mounts.extend(["--ro-bind", str(protected), str(protected)])
        if len(prompt.encode()) > 64000:
            mounts.extend(["--ro-bind", str(folder / "prompt.txt"), "/tmp/ori-task.txt"])
            prompt = "Read /tmp/ori-task.txt for your full assignment and carry it out."
        if settings.get("git_series"):
            skills = Path(__file__).resolve().parents[1] / "skills"
        else:
            skills = folder / "skills"
            skills.mkdir()
        # Allow writes only in the editor checkout, temporary storage and Kimi state.
        command = [
            "bwrap",
            "--die-with-parent",
            "--unshare-pid",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--bind",
            str(home),
            str(home),
            "--ro-bind" if settings.get("read_only") else "--bind",
            str(root),
            str(root),
            *mounts,
            "--setenv",
            "GIT_OPTIONAL_LOCKS",
            "0",
            "--chdir",
            str(root),
            "--",
            "kimi",
            "-m",
            model,
            "--skills-dir",
            str(skills),
            "--output-format",
            "stream-json",
            "-p",
            prompt,
        ]
    else:
        require(os.path.isabs(executable), f"unknown executor {executable}")
        command = [executable, "--model", model, "--effort", effort]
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
                input="" if executable == "kimi" else prompt,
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
    if executable == "kimi":
        answer, usage = kimi_response(output, home, model, effort)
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


class Handoff(Exception):
    """The chat must dispatch a native assignment after saving this checkpoint."""


def arguments(parser):
    parser.add_argument("--executor", help="native, kimi or a trusted executable")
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
            if model is None:
                model = os.environ.get("ORI_CALLER_MODEL")
            if effort is None:
                effort = os.environ.get("ORI_CALLER_EFFORT")
            if resolve and not model and (thread_id := os.environ.get("CODEX_THREAD_ID")):
                from codex_caller import caller

                model, caller_effort = caller(thread_id)
                if effort is None:
                    effort = caller_effort
            if effort is None:
                effort = "xhigh"
            require(not resolve or model, "set ORI_CALLER_MODEL or pass --model for native work")
        else:
            if resolve and model is None:
                model = latest_kimi(kimi_home())
            if effort is None:
                effort = "high"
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


def native_result(task, args, answer):
    require(task and task["attempt"] == args.attempt, "stale or unknown assignment")
    require(
        (args.model, args.effort) == (task["model"], task["effort"]),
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
