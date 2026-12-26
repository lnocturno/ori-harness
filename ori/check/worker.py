import argparse
import fcntl
import hashlib
import json
import os
import platform
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import nullcontext, suppress
from pathlib import Path

from integrations.osa_k import cli, compilation, discovery
from integrations.osa_k import reports as kit_reports
from ori.osak import analyzers

from . import kunit, lint
from .activity import Activity
from .capabilities import managed_path
from .commands import WARN, build_warnings
from .common import HERE, dump, git, oid, read_object, say
from .fingerprint import managed_bin
from .plan import Executor
from .project import assigned_project
from .report import stage_passed, successful_execution
from .resources import (
    build_memory_gib,
    execute,
    reserve_memory,
    run_slice,
    slice_name,
    stage_scope,
    stage_usage,
)
from .schedule import run_tasks

DIAG = re.compile(
    r"\b(error|fatal|warning|failed|incomplete)\s*:|\bnot ok\b|^FAIL\b|^ERROR\b|:\d+(?::\d+)?: ",
    re.I,
)


def prepare_checkout(source, work):
    """Copy writable checkout state and borrow the snapshot's immutable objects."""
    stores = []

    def share_objects(directory, names):
        path = Path(directory)
        if (
            ".git" in path.relative_to(source).parts
            and "HEAD" in names
            and "objects" in names
            and (path / "objects").is_dir()
        ):
            stores.append(path.relative_to(source) / "objects")
            return {"objects"}
        return set()

    shutil.copytree(source, work, symlinks=True, ignore=share_objects, dirs_exist_ok=True)
    for store in stores:
        info = work / store / "info"
        info.mkdir(parents=True)
        (info / "alternates").write_bytes(os.fsencode(source / store) + b"\n")


def worker(run):
    os.umask(0o077)
    lock = (run / "active.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    cfg = json.loads((run / "input.json").read_text())
    worker_start = time.monotonic()
    a = argparse.Namespace(**cfg["options"])
    tasks = cfg["assigned"]
    kunit.validate_backend(tasks, cfg["options"])
    if hashlib.sha256(HERE.read_bytes()).hexdigest() != cfg["harness_sha256"]:
        raise RuntimeError("transferred harness mismatch")
    binding = cfg["binding"]
    project = assigned_project(binding)
    if project.name != cfg["project"]:
        raise ValueError("transferred project binding mismatch")
    checks = project.checks
    reports = run / "reports"
    reports.mkdir()
    stop = threading.Event()

    activity = Activity(run, cfg, worker_start)

    def watch_client():
        while not stop.is_set():
            # A missing counter or unwritable monitor file must not disable cancellation.
            with suppress(OSError, ValueError, KeyError, IndexError, OverflowError):
                activity.sample()
            if (run / "cancel").exists() or select.select([0], [], [], 1)[0]:
                stop.set()
                return

    threading.Thread(target=watch_client, daemon=True).start()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    src = run / "src"
    if (
        oid(src) != cfg["snapshot"]
        or any(oid(src / path) != cfg[key] for key, path in checks.gitlinks.items())
        or git(src, "rev-parse", "HEAD^{tree}").decode().strip() != cfg["tree"]
    ):
        raise RuntimeError("transferred snapshot mismatch")
    cpus = min(a.jobs, len(os.sched_getaffinity(0)))
    plan = checks.plan(project.name, cfg.get("osa_k_project"))
    assignment = plan.resolve(a.only)
    if tasks != assignment.tasks or cfg["plan"] != assignment.describe():
        raise ValueError("assignment does not match the checkout inventory")
    shared = assignment.shared
    context_task = shared.producer if shared else None
    outputs = {job.name: job.outputs for job in assignment.jobs}
    owners = {stage: job for job in tasks for stage in outputs[job]}
    stages = list(owners)
    dependencies = assignment.dependencies
    width = plan.width(tasks, a.parallel, cpus)
    kernel = platform.release()
    guest = kunit.Guest(checks, cfg, kernel, reports) if assignment.guest else None
    fixed_jobs = {kunit.RUN: guest.cpus} if guest else {}
    limits = {n: step.max_jobs for n, step in assignment.steps.items() if step.max_jobs}
    environment = base_environment(run, checks)
    drivers = None
    scan_env = environment
    if plan.needs_drivers(a.only):
        drivers = run / "drivers/src"
        if not cfg.get("osa_k") or oid(drivers) != cfg["osa_k"]:
            raise RuntimeError("transferred osa-k commit mismatch")
    if assignment.scans:
        overrides = discovery.overrides(cfg["osa_k_project"], assignment.scans)
        scan_env = stage_environment(run, checks, overrides, scans=assignment.scans)
        if str(cli.config_path(src, project.config_dir)) != cfg["osa_k_config"]:
            raise ValueError("OSA-K configuration path differs from the snapshot")
        discovered = discovery.validate(drivers, src, project.name,
                                        env=scan_env, config_dir=project.config_dir)
        discovered = analyzers.resolve_scans(project, discovered, drivers, src, a.only,
                                             env=scan_env)
        if discovered != cfg.get("osa_k_project"):
            raise ValueError("OSA-K discovery differs from the transferred project")
    results = {}
    result_lock = threading.Lock()

    def record(row):
        with result_lock:
            row["finished_after_seconds"] = round(time.monotonic() - worker_start, 3)
            if row["name"] in results:
                raise RuntimeError(f"duplicate stage result: {row['name']}")
            results[row["name"]] = row
            activity.finish(row)
            say("@ori-check " + json.dumps(row))
            dump(reports / "progress.json", {"stages": list(results.values())})

    say(f"{platform.node()} | {kernel} | {len(stages)} stages | {width} concurrent / {cpus} CPUs"
        f"{' | KUnit qemu' if guest else ''}")

    def stage(name, work, cmd, jobs, *, build=False, native=False, verify=None, artifacts=(),
              memory=None, checkout=False):
        location = reports / name
        location.mkdir(exist_ok=True)
        log = location / "console.log"
        log.touch()
        started = time.monotonic()
        rc = None
        reason = ""
        examples = []
        warnings = 0
        wait_seconds = None
        ready = scheduled
        if name in dependencies:
            ready = worker_start + results[dependencies[name]]["finished_after_seconds"]
        fields = dict(dependency_seconds=round(ready - scheduled, 3),
                      queue_seconds=round(max(0, started - ready), 3))
        project_cmd = checks.commands.get(name)
        env = environment
        if project_cmd:
            env = project_cmd.environment(environment, run)
            if project_cmd.component == "build":
                env["MAKEFLAGS"] = f"-j{jobs}"
        elif name in assignment.scans or (shared and name == shared.stage):
            env = scan_env
        invalid_receipt = False
        try:
            reservation = nullcontext()
            if not plan.shared_budget:
                if memory is None:
                    memory = build_memory_gib(jobs)
                reservation = reserve_memory(memory, stop, a.timeout, a.ram_gib, a.reserve_gib,
                                             unit=stage_scope(log))
            with reservation:
                run_start = time.monotonic()
                wait_seconds = round(run_start - started, 3)
                fields["jobs"] = jobs
                fields["started_after_seconds"] = round(run_start - worker_start, 3)
                activity.begin(name, jobs, run_start)
                say(f"RUN   {name}  jobs={jobs}")
                try:
                    command = cmd
                    if checkout:
                        work.mkdir()
                        command = [sys.executable, str(HERE), "_stage_checkout", str(src), *cmd]
                    rc = execute(
                        command,
                        work,
                        job_environment(env, jobs),
                        log,
                        a.timeout,
                        stop,
                        memory,
                    )
                finally:
                    fields["run_seconds"] = round(time.monotonic() - run_start, 3)
                    fields.update(stage_usage(log))
                    # The native collector redirects compiler diagnostics to its own log.
                    raw = location / "build.log"
                    if build and raw.is_file():
                        with raw.open("rb") as source, log.open("ab") as target:
                            shutil.copyfileobj(source, target)
            if build:
                warnings = build_warnings(log)
            if type(rc) is not int or rc != 0:
                reason = f"command exited {rc}"
            elif build and warnings:
                reason = f"{warnings} build warning(s)"
            if verify:
                invalid_receipt = True
                reason = verify(location, fields, examples, rc) or reason
                invalid_receipt = False
        except Exception as err:
            if wait_seconds is None:
                wait_seconds = round(time.monotonic() - started, 3)
            reason = "; ".join(filter(None, (reason, str(err) or type(err).__name__)))
        # _account encodes a signal as 128 + signum. A missing verdict
        # must not become a reusable failure for any executor.
        incomplete = (invalid_receipt or type(rc) is not int or not 0 <= rc < 128
                      or (rc == 0 and bool(reason) and not warnings)
                      or (name in assignment.scans and rc not in (0, 1)))
        if native and rc is not None:
            try:
                if project_cmd:
                    if project_cmd.hooks.collect:
                        project_cmd.hooks.collect(work, location, rc)
                    fields["result"] = project_cmd.result(location, rc, cfg["snapshot"])
                elif name in assignment.scans:
                    database_stage = assignment.database_for(name)
                    if database_stage:
                        probe = read_object(location / "compiler-probe.json")
                        fields["compiler_observation"] = analyzers.checked_observation(
                            probe, name, project.name)
                    raw = location / "invocation"
                    if not raw.is_dir():
                        raise ValueError("missing OSA-K invocation")
                    fields["archive_sha256"] = kit_reports.pack(drivers, location)
                    # Keep the original in the worker workspace until transport finishes.
                    raw.rename(run / ("packed-" + name))
                    # Compiler consumers run in the producer checkout.
                    tree = run / ("work-" + context_task) if database_stage else work
                    report = analyzers.verify_native_report(
                        project, name, location, cfg, drivers=drivers,
                        database_stage=database_stage, work=tree, status=rc,
                    )
                    fields["invocation_id"] = report["invocation_id"]
                    fields["osa_k_timing"] = dict(
                        invocation=report["invocation_timing"], analyzer=report["timing"],
                        slowest_operations=report["slowest_operations"],
                    )
                    diagnostics = report["diagnostics"]
                    fields["occurrences"] = diagnostics["occurrences"]
                    if rc == 1:
                        reason = f"{report['findings']} active finding(s)"
                        examples = [text[:400] for text in kit_reports.examples(diagnostics)]
                    if any(oid(tree / path) != cfg[key] for key, path in checks.gitlinks.items()):
                        raise ValueError(f"{name}: submodule checkout differs from the snapshot")
            except (OSError, ValueError, KeyError, TypeError, IndexError,
                    subprocess.SubprocessError) as err:
                incomplete = True
                reason = "; ".join(filter(None, (reason, str(err) or type(err).__name__)))
        if reason and name not in assignment.scans:
            files = [*location.glob("*/report.txt"), log]
            for path in files:
                if not path.is_file():
                    continue
                with path.open(errors="replace") as stream:
                    for raw in stream:
                        line = raw.strip().replace(str(work) + "/", "")
                        if not (DIAG.search(line) or build and WARN.search(line)):
                            continue
                        if line[:400] not in examples:
                            examples.append(line[:400])
                        if len(examples) >= 12:
                            break
                if len(examples) >= 12:
                    break
        row = dict(
            name=name,
            exit_code=rc,
            reason=reason,
            seconds=round(time.monotonic() - started, 1),
            warnings=warnings,
            memory_wait_seconds=wait_seconds,
            examples=examples,
            command=list(map(str, cmd)),
            log=f"{name}/console.log",
        )
        row["state"] = ("INCOMPLETE" if incomplete else
                        "PASS" if successful_execution(row) else "FAIL")
        evidence = [
            *location.glob("result.json"),
            *location.glob("shared.json"),
            *location.glob("compile_commands.json"),
            *location.glob("build.log"),
            *location.glob("export.stderr"),
            *location.glob("export.json"),
            *location.glob("compiler-probe.json"),
            *location.glob(kit_reports.ARCHIVE),
            *(p for p in sorted((location / "invocation").rglob("*")) if p.is_file()),
            *(path for pattern in artifacts for path in sorted(location.glob(pattern))),
        ]
        row["reports"] = [str(path.relative_to(reports)) for path in evidence]
        row.update(fields)
        record(row)
        say(f"{row['state']:5} {name}  {row['seconds']}s  {reason}")
        for message in examples[:2]:
            say("      " + message)
        return row

    def unfinished(name, state, reason):
        record(dict(name=name, state=state, reason=reason, examples=[], exit_code=None))

    def task(name, jobs):
        owner = owners[name]
        work = run / ("work-" + owner)
        try:
            if stop.is_set():
                unfinished(name, "CANCELLED", "run cancelled")
                return
            kind = assignment.steps[name].executor
            if build_stage := assignment.database_for(name):
                if (results[build_stage]["exit_code"] != 0
                        or not (reports / build_stage / "shared.json").is_file()):
                    reason = (
                        "shared compiler context unavailable; "
                        f"see {build_stage}/console.log"
                    )
                    record(
                        dict(
                            name=name,
                            state="BLOCKED",
                            reason=reason,
                            examples=[],
                            exit_code=None,
                            reports=[f"{build_stage}/console.log"],
                        )
                    )
                    say(f"BLOCKED {name}: {reason}")
                    return
                cmd = [
                    "unshare",
                    "--mount",
                    "--propagation",
                    "private",
                    sys.executable,
                    str(HERE),
                    "_consume_database",
                    binding,
                    str(run),
                    context_task,
                    name,
                    build_stage,
                ]
                stage(name, run, cmd, jobs, native=True)
                return
            build = None
            if shared and name == shared.stage:
                build = [
                    sys.executable, str(HERE), "_shared_build", binding,
                    str(work), str(reports / shared.stage),
                ]
            if kind == Executor.LINT:
                lint.stage(stage, work, project, cfg, jobs, reports / name)
            elif kind == Executor.MODULE:
                guest.build(stage, work, build, jobs)
            elif kind == Executor.GUEST:
                guest.run(stage, record, work, results[dependencies[name]])
            elif kind == Executor.EXPORT:
                stage(name, work, build, jobs, build=True, checkout=True)
            else:
                cmd = (checks.commands[name].argv if kind == Executor.COMMAND
                       else analyzers.command(project, name, drivers, reports))
                stage(name, work, cmd, jobs, native=True, checkout=True,
                      build=kind == Executor.COMMAND and checks.commands[name].component == "build")
        except Exception as exc:
            if name in results:
                raise
            unfinished(name, "ERROR", str(exc) or type(exc).__name__)
            say(f"ERROR {name}: {exc}")
        finally:
            # Shared readers and the guest use the same immutable build checkout.
            if owner != context_task and name == outputs[owner][-1] and work.exists():
                shutil.rmtree(work)

    scheduled = time.monotonic()
    try:
        budget = a.ram_gib if plan.shared_budget else None
        with run_slice(slice_name(run), cpus, memory_gib=budget):
            run_tasks(stages, cpus, width, fixed_jobs, task, dependencies=dependencies,
                      max_jobs=limits, ram_gib=a.ram_gib, shared_budget=plan.shared_budget)
        rows = list(results.values())
        state = (
            "PASS"
            if assignment.matches(rows)
            and all(stage_passed(x) for x in rows)
            and not stop.is_set()
            else "FAIL"
        )
        dump(
            reports / "summary.json",
            dict(
                state=state,
                stages=sorted(rows, key=lambda x: x["name"]),
                options=cfg["options"],
                head=cfg["head"],
                snapshot=cfg["snapshot"],
                tree=cfg["tree"],
                kernel=kernel,
                jobs=cpus,
                parallel=width,
                setup_seconds=round(scheduled - worker_start, 3),
                guest_cpus=guest.cpus if guest else None,
                seconds=round(time.monotonic() - worker_start, 3),
                sampled_peak_memory_bytes=activity.peak or None,
            ),
        )
        return int(state != "PASS")
    finally:
        lock.close()


def job_environment(environment, jobs):
    return dict(environment, BUILD_JOBS=str(jobs), PYTHON_CPU_COUNT=str(jobs), j=str(jobs))


def reprobe(run, project):
    """Repeat compiler checks under the producer path recorded in the database."""
    inputs = read_object(run / "inputs.json")
    root = run / ("work-" + inputs["owner"])
    (run / "src").rename(root)
    environment = stage_environment(run, project.checks, inputs["overrides"])
    build_env = job_environment(environment, inputs["build_jobs"])
    requested = compilation.requested_build(inputs["build_variables"], build_env)
    if requested != read_object(run / "shared.json")["build"]:
        raise ValueError("changed compiler build inputs")
    database = run / analyzers.DB_NAME
    return {
        name: analyzers.compiler_probe(run / "drivers/src", root, project, name, database,
                                       None, job_environment(environment, jobs))
        for name, jobs in inputs["jobs"].items()
    }


def base_environment(run, checks):
    scratch = run / "tmp"
    scratch.mkdir(exist_ok=True)
    environment = dict(
        os.environ,
        TMPDIR=str(scratch),
        XDG_CACHE_HOME=str(run / "cache"),
        PATH=managed_path(),
        PYTHONDONTWRITEBYTECODE="1",
        LC_ALL="C",
        UV_CACHE_DIR=str(run / "uv"),
        UV_PYTHON_DOWNLOADS="never",
        UV_CONCURRENT_DOWNLOADS="4",
    )
    if checks.environment:
        environment.update(checks.environment(platform.release()))
    index = Path.home() / ".local/share/ori-check/python-index"
    if (index / "index.html").is_file():
        # Allow newer dependencies from the normal index.
        environment["UV_INDEX"] = index.as_uri()
        environment["UV_INDEX_STRATEGY"] = "unsafe-first-match"
    environment.pop("GITLAB_CI", None)
    environment.pop("OSA_K", None)
    return environment


def stage_environment(run, checks, overrides=(), *, scans=()):
    """Keep analyzer settings with the probes, export and scans that need them."""
    environment = base_environment(run, checks)
    if checks.scans.environment:
        environment.update(checks.scans.environment(platform.release()))
    # Only provisioned binaries are selectable. Never apply a checkout patch on the worker.
    for tool, relative in checks.scans.variants:
        if tool not in scans:
            continue
        patch = run / "src" / relative
        if not patch.resolve().is_relative_to((run / "src").resolve()):
            raise ValueError(f"{tool}: patch outside the selected checkout")
        digest = hashlib.sha256(patch.read_bytes()).hexdigest()
        directory = managed_bin().parent / "variants" / digest
        if not (directory / tool).is_file() or not os.access(directory / tool, os.X_OK):
            raise ValueError(f"{tool}: missing worker variant for {relative} ({digest})")
        environment["PATH"] = str(directory) + os.pathsep + environment["PATH"]
    # Probe and run start in different directories. Leave bare names for PATH lookup.
    for key in overrides:
        value = environment.get(key)
        if value and os.sep in value:
            environment[key] = os.path.join(os.getcwd(), value)
    return environment
