"""Plan, dispatch and recover project investigations and journal work."""

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

from ori.agents import execution, profiles
from ori.audit import investigation
from ori.common.git import CheckBlocked, CheckError, main_checkout
from ori.common.task_tree import require
from ori.journal import repair
from ori.journal import store as journal
from ori.project import registry
from ori.project import selection as checkout_selection
from ori.project import sources as projects

from . import selection, triage, workflow, workspace

RUN_PAGE_SIZE = 10


def commands(parser, kind):
    parser.set_defaults(kind=kind, entrypoint=main)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        sub = actions.add_parser(action)
        if action == "plan":
            sub.add_argument("--full", action="store_true", help="include the full selection")
        sub.add_argument(
            "--prompt", required=kind == "audit", help="user instructions, use - for stdin"
        )
        if kind != "audit":
            sub.add_argument("--project", help="registered target project")
            sub.add_argument("--all", action="store_true", help="include all projects")
            sub.add_argument("--run", help="only discoveries originating in this audit")
            if kind == "triage":
                sub.add_argument(
                    "--reassess", action="store_true", help="include previous decisions by ID"
                )
            else:
                repair.arguments(sub)
        else:
            investigation.arguments(sub)
        sub.add_argument(
            "paths", nargs="*", help="paths or journal IDs" if kind != "audit" else "relative paths"
        )
        sub.add_argument(
            "--executor",
            help=" or ".join(execution.EXECUTORS) + (
                " (one per assignment, e.g. native,native)" if kind == "audit" else ""
            ),
        )
        sub.add_argument("--model", action="append", default=[], metavar="[A-N=]MODEL")
        sub.add_argument("--effort", action="append", default=[], metavar="[A-N=]LEVEL")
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
    submit.add_argument("--assignment", required=True)
    execution.submission(submit)


def assignments(args, assessor=None):
    names = args.executor.split(",")
    require(
        set(names) <= set(execution.EXECUTORS),
        f"select executors from {', '.join(execution.EXECUTORS)}",
    )
    require(args.kind == "audit" or len(names) == 1, "select one executor for repairs or triage")
    settings = {
        f"A-{i}": argparse.Namespace(executor=name, model=None, effort=None,
                                   timeout=args.timeout, preferences=args.preferences)
        for i, name in enumerate(names, 1)
    }
    for key in ("model", "effort"):
        for value in getattr(args, key):
            name, sep, option = value.partition("=")
            if not sep and len(names) == 1:
                name, option = "A-1", value
            require(
                name in settings and option.strip() and getattr(settings[name], key) is None,
                f"specify --{key} A-N=VALUE once per assignment",
            )
            setattr(settings[name], key, option)
    role = {"audit": "auditor", "triage": "assessor", "fix": "repair"}[args.kind]
    resolved = {
        slot: dict(role=role, **execution.settings(v, resolve=args.action == "run"))
        for slot, v in settings.items()
    }
    efforts = {}
    for config in (*resolved.values(), assessor):
        if config and config["executor"] == "kimi":
            effort = efforts.setdefault(config["model"], config["effort"])
            require(effort == config["effort"], "Kimi slots sharing a model need the same effort")
    return resolved


def needs_project(args):
    """Run IDs and qualified IDs already identify their projects."""
    if args.kind == "audit":
        return True
    by_id = args.paths and all(journal.QUALIFIED.fullmatch(p) for p in args.paths)
    return not (args.all or args.run or by_id)


def preview(plan):
    """Keep assignment data out of the coordinator's default preview."""
    keys = ("kind", "assignments", "repository", "base", "ref", "context", "origin")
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


def run_summary(path, kind, *, collect):
    plan = workspace.read(path)
    require(isinstance(plan, dict) and plan.get("kind") == kind and journal.text(plan.get("id")),
            "invalid investigation plan")
    row = workflow.status(path.parent, brief=True, plan=plan, collect=collect)
    keys = ("id", "kind", "repository", "ref", "base", "status", "active", "folder")
    summary = {k: row[k] for k in keys if k in row}
    if "repository" in summary:
        require(journal.text(summary["repository"]), "invalid run repository")
    if any(p["status"] == "running" and p.get("controller") == "missing"
           for p in row["passes"].values()):
        summary["controller"] = "missing"
    return summary


def recent_runs(kind, page, *, collect):
    require(page > 0, "page numbers start at 1")
    skip = (page - 1) * RUN_PAGE_SIZE
    result = dict(runs=[], next_page=None)

    def unreadable(path, error):
        # A collecting CLI call must surface any failure to import checkpoints.
        if collect:
            raise error
        result["incomplete"] = True

    paths = []
    for path in workspace.plans(kind=kind, on_error=unreadable):
        try:
            paths.append((path.stat().st_mtime_ns, path))
        except OSError as error:
            unreadable(path, error)
    for _, path in sorted(paths, reverse=True):
        if skip:
            skip -= 1
            continue
        if len(result["runs"]) == RUN_PAGE_SIZE:
            result["next_page"] = page + 1
            break
        try:
            result["runs"].append(run_summary(path, kind, collect=collect))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration,
                ArithmeticError, sqlite3.Error, CheckBlocked, CheckError) as error:
            unreadable(path, error)
    return result


def dispatch(repo, args, stdin):
    require(getattr(args, "journal_assignment", None) is None,
            "a private journal cannot coordinate a run")
    if args.kind != "audit":
        from ori.journal.cli import require_coordinator

        require_coordinator(repo)
    if args.action == "status":
        if not args.id:
            require(not args.reports, "specify a run ID for reports")
            return recent_runs(args.kind, 1 if args.page is None else args.page, collect=True)
        require(args.page is None, "--page is for listing runs")
    if args.action in ("plan", "run"):
        config = profiles.load()
        execution.configure(args, args.kind, config=config)
        repos = projects.registry()
        if args.kind == "audit":
            repo = checkout_selection.checkout(args, cwd=repo)
        else:
            require(not (args.all and args.project), "choose --all or --project")
        require(args.project is None or journal.text(args.project), "empty project name")
        if args.project is not None or needs_project(args):
            inferred = args.project is None
            args.project = projects.discover(repo, repos, args.project)
            require(args.project, "specify --project or run inside a registered project")
            if inferred and args.kind != "audit":
                registry.verify_owner(args.project, repo)
            projects.repository(repos, args.project)
        request = stdin.read() if args.prompt == "-" else args.prompt or ""
        require(args.prompt is None or request.strip(), "empty prompt")
        require("\0" not in request, "invalid prompt")
        if args.kind != "audit":
            planner = repair if args.kind == "fix" else triage
            plan = dict(planner.plan(repos, args), request=request)
        else:
            # Resume from this clone even if the selected worktree is later removed.
            repos[args.project]["path"] = str(main_checkout(repo))
            plan = investigation.plan(repos, args, request, repo, config)
        if args.kind != "audit" and not (plan.get("known") or plan.get("plans")):
            return dict(
                status="completed",
                **{k: plan[k] for k in ("base", "plans") if k in plan},
                targets=0,
                findings=[],
                passes={},
                context_only=plan["context_only"],
            )
        plan["assignments"] = assignments(args, plan.get("triage"))
        if args.action == "plan":
            if args.full:
                return {k: v for k, v in plan.items() if k != "request"}
            return preview(plan)
        if args.kind == "audit":
            with registry.writable() as db:
                registry.check_owner(db, args.project, main_checkout(repo), plan["base"],
                                     claim=True)
        identity = uuid.uuid4().hex[:12]
        if args.kind == "fix":
            repair.branches(repos, plan, identity, args.branch)
        plan.update(id=identity, started=time.time())
        # A later registration change must never redirect a pending repair.
        parts = plan["plans"].values() if "plans" in plan else [plan]
        names = {name for part in parts for name in (part["repository"], *part["context"])}
        plan["projects"] = {name: repos[name] for name in sorted(names)}
        owner = next(iter(parts))["repository"]
        folder = workspace.directory(owner, args.kind, identity)
        folder.mkdir(mode=0o700, parents=True)
        if args.kind == "audit":
            known = investigation.start(plan)
            if known:
                workspace.save(folder / "known.json", known)
        else:
            slot = next(iter(plan["assignments"]))
            for name, part in plan.get("plans", {"": plan}).items():
                target = workspace.directory(part["repository"], args.kind, identity)
                selection.create(target / name / slot, part.pop("known"))
        workspace.save(folder / "run.json", plan)
    else:
        require(re.fullmatch(r"[a-f0-9]{12}", args.id), "invalid run ID")
        folder = workspace.locate(args.id)
        plan = workspace.read(folder / "run.json")
        require(args.kind == plan.get("kind"), "use the original audit, triage or fix command")
        if args.action == "status":
            return workflow.status(folder, reports=args.reports, plan=plan)
        if args.action == "resume" and getattr(args, "branch", None):
            require(workflow.status(folder)["status"] == "undelivered", "no undelivered series")
    return workflow.advance(folder, args, stdin)


def main(args):
    try:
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
