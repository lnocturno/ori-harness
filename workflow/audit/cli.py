"""Plan or run a fresh static audit, resume an interrupted pass or read its reports."""

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import execution
from git_ops import CheckBlocked, CheckError
from task_tree import require

from . import investigation, journal, projects, repair, runner, selection, triage

RUN_PAGE_SIZE = 10


def duration(value):
    match = re.fullmatch(r"([1-9][0-9]*)([smh]?)", value)
    if not match:
        raise argparse.ArgumentTypeError("expected a positive duration such as 30m or 1h")
    return int(match[1]) * {"s": 1, "": 1, "m": 60, "h": 3600}[match[2]]


def options(argv, *, kind="audit"):
    description = {"audit": __doc__, "fix": repair.__doc__, "triage": triage.__doc__}
    parser = argparse.ArgumentParser(description=description[kind], allow_abbrev=False)
    parser.set_defaults(kind=kind)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        sub = actions.add_parser(action, allow_abbrev=False)
        if action == "plan":
            sub.add_argument("--full", action="store_true", help="include the full selection")
        sub.add_argument("--project", help="registered target project")
        sub.add_argument(
            "--prompt", required=kind == "audit", help="user instructions, use - for stdin"
        )
        if kind != "audit":
            sub.add_argument("--all", action="store_true", help="include all projects")
            sub.add_argument("--run", help="only discoveries originating in this audit")
            if kind == "triage":
                sub.add_argument(
                    "--reassess", action="store_true", help="include previous decisions by ID"
                )
            else:
                sub.add_argument("--branch", help="new local branch for the resulting series")
                sub.add_argument(
                    "--priority", choices=(*journal.PRIORITIES, "all"),
                    help="default: high and normal, plus explicitly named IDs",
                )
        else:
            sub.add_argument("--ref", help="override the primary repository revision")
            sub.add_argument(
                "--time", type=duration, help="keep investigating for this duration, e.g. 30m or 2h"
            )
            sub.add_argument("--blind", action="store_true", help="omit known observations")
            sub.add_argument(
                "--triage",
                choices=(*execution.EXECUTORS, "none"),
                help="override the final handoff for new findings",
            )
        sub.add_argument(
            "paths", nargs="*", help="paths or finding IDs" if kind != "audit" else "relative paths"
        )
        sub.add_argument(
            "--executor",
            help="native or kimi" if kind != "audit" else "native, kimi or both (native,kimi)",
        )
        sub.add_argument("--model", action="append", default=[], metavar="[EXECUTOR=]MODEL")
        sub.add_argument("--effort", action="append", default=[], metavar="[EXECUTOR=]LEVEL")
        sub.add_argument(
            "--timeout",
            type=int,
            metavar="SECONDS",
            help="hard limit per CLI attempt, including retries (default: no hard limit)",
        )
    status = actions.add_parser("status")
    status.add_argument("id", nargs="?")
    status.add_argument("--reports", action="store_true")
    status.add_argument("--page", type=int, help="one-based page of recent runs")
    resume = actions.add_parser("resume")
    resume.add_argument("id")
    if kind == "fix":
        resume.add_argument("--branch", help="choose a free name after a delivery conflict")
    submit = actions.add_parser("submit")
    submit.add_argument("id")
    execution.submission(submit)
    if kind == "audit":
        actions.add_parser("projects", help="list registered projects and local paths")
        register = actions.add_parser("register", help="register or relocate a project")
        register.add_argument("name")
        register.add_argument("path", type=Path)
        register.add_argument("--ref", help="default local branch")
        for name in ("findings", "reopen"):
            sub = actions.add_parser(name, allow_abbrev=False)
            sub.add_argument("--project")
            if name == "reopen":
                sub.add_argument("finding")
            else:
                sub.add_argument("--all", action="store_true", help="include all projects")
                sub.add_argument("paths", nargs="*")
                journal.filters(sub)
                sub.add_argument("--closed", action="store_true")
    args = parser.parse_args(argv)
    if args.action in ("plan", "run"):
        execution.configure(args, kind)
    return args


def models(args):
    names = args.executor.split(",")
    require(
        set(names) <= set(execution.EXECUTORS) and len(set(names)) == len(names),
        "select native, kimi or both once",
    )
    require(args.kind == "audit" or len(names) == 1, "select one executor for repairs or triage")
    settings = {
        n: argparse.Namespace(executor=n, model=None, effort=None, timeout=args.timeout,
                              preferences=args.preferences)
        for n in names
    }
    for key in ("model", "effort"):
        for value in getattr(args, key):
            name, sep, option = value.partition("=")
            if not sep and len(names) == 1:
                name, option = names[0], value
            require(
                name in settings and option.strip() and getattr(settings[name], key) is None,
                f"specify --{key} EXECUTOR=VALUE once per executor",
            )
            setattr(settings[name], key, option)
    return {n: execution.settings(v, resolve=args.action == "run") for n, v in settings.items()}


def needs_project(args):
    """Run IDs and global finding IDs already identify their projects."""
    if args.action == "reopen":
        return False
    if args.kind == "audit" and args.action != "findings":
        return True
    by_id = args.paths and all(re.fullmatch(r"F-[0-9]+", p) for p in args.paths)
    return not (args.all or args.run or by_id)


def preview(plan):
    """Keep assignment data out of the coordinator's default preview."""
    keys = ("kind", "models", "repository", "base", "ref", "context", "origin")
    if plan["kind"] == "audit":
        keys += ("scope", "time", "triage", "blind")
        return {k: plan[k] for k in keys if k in plan} | {"known_count": len(plan["known"])}
    parts = plan["plans"].values() if "plans" in plan else [plan]
    selected = {}
    for part in parts:
        project = part["repository"]
        selected[project] = selected.get(project, 0) + len(part["known"])
    result = dict(
        {k: plan[k] for k in keys if k in plan},
        selected=selected, groups=len(parts), context_only=len(plan.get("context_only", [])),
    )
    if plan["kind"] == "fix":
        result["priorities"] = journal.priority_counts(
            item for part in parts for item in part["known"]
        )
    return result


def recent_runs(run_dir, kind, page):
    require(page > 0, "page numbers start at 1")
    skip = (page - 1) * RUN_PAGE_SIZE
    paths = sorted(
        run_dir.glob("*/run.json"), key=lambda p: (p.stat().st_mtime_ns, p), reverse=True
    )
    runs = []
    for path in paths:
        plan = runner.read(path)
        if kind != plan.get("kind"):
            continue
        if skip:
            skip -= 1
            continue
        if len(runs) == RUN_PAGE_SIZE:
            return dict(runs=runs, next_page=page + 1)
        row = runner.status(path.parent, brief=True, plan=plan)
        keys = ("id", "kind", "repository", "ref", "base", "status", "active", "folder")
        runs.append({k: row[k] for k in keys if k in row})
    return dict(runs=runs, next_page=None)


def dispatch(repo, args, stdin):
    root = projects.directory()
    if not (root / journal.DB).exists():
        projects.initialize(root, projects.HARNESS)
    if args.action == "register":
        projects.register(args.name, args.path, args.ref)
        return projects.registry()
    repos = projects.registry()
    if args.action == "projects":
        projects.discover(repo, repos)
        return repos
    if args.action in ("findings", "plan", "run", "reopen"):
        require(not (getattr(args, "all", False) and args.project), "choose --all or --project")
        if args.project or needs_project(args):
            args.project = projects.discover(repo, repos, args.project)
            require(args.project, "specify --project or run inside a registered project")
            projects.repository(repos, args.project)
    run_dir = root / "runs"
    if args.action == "findings":
        return journal.select(
            root,
            args.paths,
            project=args.project,
            closed=args.closed,
            assessment=args.assessment,
            priority=args.priority,
            run=args.run,
        )
    if args.action == "reopen":
        require(re.fullmatch(r"F-[0-9]+", args.finding), "expected a finding ID")
        return journal.reopen(root, args.finding, project=args.project)
    if args.action == "status":
        if not args.id:
            require(not args.reports, "specify a run ID for reports")
            return recent_runs(run_dir, args.kind, 1 if args.page is None else args.page)
        require(args.page is None, "--page is for listing runs")
    if args.action in ("plan", "run"):
        request = stdin.read() if args.prompt == "-" else args.prompt or ""
        require(args.prompt is None or request.strip(), "empty prompt")
        require("\0" not in request, "invalid prompt")
        if args.kind != "audit":
            workflow = repair if args.kind == "fix" else triage
            plan = dict(workflow.plan(repos, root, args), request=request)
        else:
            plan = investigation.plan(repos, root, args, request)
        if args.kind != "audit" and not (plan.get("known") or plan.get("plans")):
            return dict(
                status="completed",
                **{k: plan[k] for k in ("base", "plans") if k in plan},
                targets=0,
                findings=[],
                passes={},
                context_only=plan["context_only"],
            )
        plan.update(models=models(args))
        if args.action == "plan":
            if args.full:
                return {k: v for k, v in plan.items() if k != "request"}
            return preview(plan)
        identity = uuid.uuid4().hex[:12]
        if args.kind == "fix":
            repair.branches(repos, plan, identity, args.branch)
        if plan.get("time"):
            plan["deadline"] = time.time() + plan["time"]
            # Reserve the last minute (less for short runs) for writing up.
            plan["repeat_until"] = plan["deadline"] - min(60, plan["time"] / 10)
        # A later registration change must never redirect a pending repair.
        parts = plan["plans"].values() if "plans" in plan else [plan]
        names = {name for part in parts for name in (part["repository"], *part["context"])}
        plan["projects"] = {name: repos[name] for name in sorted(names)}
        folder = run_dir / identity
        folder.mkdir(mode=0o700, parents=True)
        if args.kind == "audit":
            known = plan.pop("known")
            plan["known_ids"] = [item["id"] for item in known]
            if known:
                runner.save(folder / "known.json", known)
        else:
            executor = next(iter(plan["models"]))
            for name, part in plan.get("plans", {"": plan}).items():
                selection.create(folder / name / executor, part.pop("known"))
        runner.save(folder / "run.json", dict(plan, id=identity))
    else:
        require(re.fullmatch(r"[a-f0-9]{12}", args.id), "invalid run ID")
        folder = run_dir / args.id
        require((folder / "run.json").is_file(), "unknown audit run")
        plan = runner.read(folder / "run.json")
        if args.action == "status":
            return runner.status(folder, reports=args.reports)
        require(
            args.kind == plan.get("kind"),
            "use the original audit, triage or fix command",
        )
        if args.action == "resume" and getattr(args, "branch", None):
            require(runner.status(folder)["status"] == "undelivered", "no undelivered series")
    return runner.advance(folder, args, stdin)


def main(argv, *, kind="audit"):
    try:
        args = options(argv, kind=kind)
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", newline="")
        print(json.dumps(dispatch(Path.cwd(), args, sys.stdin), indent=2, ensure_ascii=False))
    except (
        CheckBlocked,
        CheckError,
        OSError,
        ValueError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
