import argparse
import json
import os
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

from .common import command_errors, dump, git, read_object, say
from .history import lookup, report_directory, same_run_settings
from .profile import config_path, host_settings, load_profile
from .project import bound_project
from .snapshot import input_revision, reject_private_inputs, select_source, series_base
from .timing import Timeline
from .transport import environment_key


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return n


def add_commands(group):
    run_commands(group, osak=False, options=check_options)


def check_options(p):
    p.add_argument("--base", help="committed series base for lint and Checkpatch")
    p.add_argument(
        "--guest-cpus",
        type=positive,
        help="QEMU vCPUs, independent of host compilation jobs (default: profile setting)",
    )
    p.add_argument("--memory", type=positive, help="guest RAM in MiB within the host budget")


def run_commands(group, *, osak, options):
    plan = group.add_subparsers().add_parser(
        "plan", help="show the execution plan locally", argument_default=argparse.SUPPRESS,
    )
    plan.add_argument("--format", choices=("text", "json"), default="text")
    for parser in (group, plan):
        run_options(parser)
        options(parser)
    group.set_defaults(entrypoint=run, reuse=False, osak=osak, only=None, base=None,
                       config=config_path(), repo=Path.cwd(), timeout=10800)


def display_plan(meta):
    try:
        from ori.ui.console import console, context
        from ori.ui.table import grid
    except ModuleNotFoundError as exc:
        if exc.name != "rich":
            raise
        raise ValueError("Install Rich from requirements.txt or use --format json") from exc
    out = console()
    context(out, ("Project", meta["project"]), ("Scope", meta["scope"]),
            ("Snapshot", meta["snapshot"]))
    rows = [(step["component"], step["name"], step["executor"], step["after"] or "—")
            for step in meta["plan"]]
    out.print(grid(("Component", "Stage", "Executor", "After"), rows, width=out.width))


def run(args):
    with command_errors():
        return local(args)


def run_options(p):
    reuse = p.add_mutually_exclusive_group()
    reuse.add_argument(
        "--reuse",
        dest="reuse",
        action="store_true",
        help="return the last applicable local PASS or FAIL before starting a run",
    )
    reuse.add_argument(
        "--fresh",
        dest="reuse",
        action="store_false",
        help="run again even if a matching report exists (default)",
    )
    p.add_argument("--profile", help="profile name in the user configuration")
    p.add_argument("--config", type=Path)
    p.add_argument("--target", action="append", help="select an allowed SSH target (repeatable)")
    p.add_argument(
        "--repo", type=Path,
        help="worktree of a clone bound by ori project bind (default: current directory)",
    )
    p.add_argument(
        "--ref", metavar="REV", help="check this local Git revision, excluding worktree edits"
    )
    p.add_argument("--output", type=Path, help="parent directory for unique local reports")
    p.add_argument("--jobs", "-j", type=positive, help="reduce the per-host profile CPU budget")
    p.add_argument(
        "--parallel", type=positive, help="reduce the profile limit on simultaneous checks"
    )
    p.add_argument(
        "--timeout", type=positive, help="wall time per check, in seconds"
    )


def prior_result(args, root, parent, revision, project):
    from .controller import confirm_environment

    scope = project.checks.coverage.full_scope
    head, dirty = revision
    if dirty:
        return None
    profile, hosts, parallel = load_profile(args)
    request = dict(profile=profile, transport="rsync", configured_hosts=host_settings(hosts),
                   options=dict(timeout=args.timeout, parallel=parallel))

    def compatible(folder, manifest):
        return same_run_settings(request, manifest) and manifest.get("base") == args.base

    try:
        result = lookup(
            root, parent, head, scope, project=project, profile=profile,
            compatible=compatible, additional_parent=report_directory(project, head),
            base=args.base, only=args.only,
        )
        if result:
            if result["status"] == "INCOMPLETE":
                say("Previous check was incomplete, starting a fresh run")
                return None
            receipt = read_object(Path(result["report"]) / "input.json")
            host = next((h for h in hosts if h.target == receipt.get("target")), None)
            expected = receipt.get("environment")
            if not host or environment_key(host, project.checks) != expected:
                say("Worker environment changed, starting a fresh run")
                return None
            confirm_environment(root, Path(result["report"]), receipt, project, host, scope)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError,
            SyntaxError, sp.SubprocessError) as err:
        say(f"Saved result could not be verified ({err}); starting a fresh run")
        return None
    if result is None:
        return None
    source = f" ({','.join(args.only)})" if args.only else ""
    if not args.only and result["report_scope"] == "selected":
        source = " from a partial run"
    checked = result["checked_head"]
    if checked != head:
        say(f"Series rewrite: checked {checked}, final {head}, tree {result['tree']}")
    say(f"Saved {result['status']} for {result['scope']}{source} at {head} | {result['report']}")
    if result["status"] == "FAIL":
        for reason in [*result["failed_stages"], *result["issues"]]:
            say("  " + reason)
        return 1
    return 0


def local(args):
    from .controller import resolve_snapshot, with_target

    timer = Timeline()
    # Pin and export only objects already present on the workstation.
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    root = Path(os.fsdecode(git(args.repo, "rev-parse", "--show-toplevel")).strip()).resolve()
    revision = input_revision(root, args.ref)
    project = bound_project(root, revision[0])
    if args.osak:
        project = project.for_osak()
    else:
        args.base = series_base(root, revision[0], project, args.base)
    reject_private_inputs(root, revision, project.private_paths)
    policy = project.checks.plan(project.name)
    policy.validate_selection(args.only, pending=True)
    if hasattr(args, "format"):
        with tempfile.TemporaryDirectory(prefix="ori-check-plan-") as tmp:
            source = select_source(root, args.ref, Path(tmp) / "src", revision=revision)
            project.validate_revision(source.repo, source.commit)
            meta = dict(project=project.name, snapshot=source.commit,
                        scope=policy.coverage.scope(args.only))
            resolve_snapshot(project, source, Path(tmp), args.only, meta)
            meta.pop("osa_k_project", None)
            if not args.osak:
                meta["base"] = args.base
            if args.format == "json":
                print(json.dumps(meta, indent=2))
            else:
                display_plan(meta)
            return 0
    parent = (args.output or report_directory(project, revision[0])).expanduser().resolve()
    if parent.is_relative_to(root):
        raise ValueError("report directory must be outside the tree being checked")
    if args.reuse:
        saved = prior_result(args, root, parent, revision, project)
        if saved is not None:
            say(f"Reused report in {timer.finish()[0]:.2f}s")
            return saved
    parent.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=parent))
    say(f"Local reports: {out}")
    try:
        return with_target(args, root, out, project=project, revision=revision, timer=timer)
    except (OSError, ValueError, RuntimeError, sp.CalledProcessError) as err:
        failure = dict(state="ERROR", reason=str(err), directory=str(out))
        dump(out / "harness-error.json", failure)
        print(f"Harness error: {out / 'harness-error.json'}", file=sys.stderr)
        raise
