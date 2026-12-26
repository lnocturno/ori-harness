"""Select one source revision, select one capable host and collect evidence."""

import concurrent.futures
import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess as sp
import tempfile
import threading
import time
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from integrations.osa_k import discovery
from ori.common.ssh import ssh
from ori.osak import analyzers

from . import kunit
from .bundle import build_runner
from .common import dump, git, read_object, say
from .history import verify_collected
from .packs import write_packs
from .plan import RunPlan
from .profile import Host, host_settings, load_profile
from .project import assignment_key
from .report import SCHEMA, input_id, outcome, overview, runner_digest, stage_artifacts
from .resources import build_memory_gib
from .snapshot import Source, select_source
from .timing import Timeline, collected_bytes, statistics
from .transport import (
    SETUP_TIMEOUT,
    environment,
    environment_key,
    prepare_transfer,
    sync,
    workspace,
)


@dataclass
class Node:
    host: Host
    folder: Path
    remote: str
    prefix: list
    caps: dict
    assignment: RunPlan | None = None
    width: int = 1
    guardian: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)
    timer: Timeline = field(default_factory=Timeline)
    runtime: dict = field(default_factory=dict)

    def release(self, issues):
        try:
            self.guardian.close()
        except (OSError, RuntimeError) as err:
            issues.append(str(err))

    def command(self, *args):
        return ssh(self.host.target, [*self.prefix, "python3", self.remote + "/ori-check", *args])


def prepare(stack, host, folder, runner, run, project):
    tasks = run.tasks
    probe = ["_probe", project]
    if run.guest:
        if not host.guest_cpus or not host.guest_mib:
            raise ValueError("KUnit requires guest_cpus and guest_mib in the host profile")
        probe.append("kunit" if len(tasks) == 1 else "guest")
    if run.shared:
        probe.append("shared")
    if run.commands:
        probe.extend(["commands", *run.commands])
    base, prefix = environment(host)
    remote = stack.enter_context(workspace(host.target, base))
    sync("-a", "--", runner(), f"{host.target}:{remote}/ori-check")
    node = Node(host, folder, remote, prefix, {})
    node.caps = json.loads(sp.check_output(node.command(*probe), timeout=SETUP_TIMEOUT))
    node.host = host.resolve(node.caps)
    return node


def can_run(plan, node, tasks):
    if not node.caps["stage_runtime"] or not plan.host_supports(node.caps, tasks):
        return False
    if node.host.ram_gib < build_memory_gib(1):
        return False
    return kunit.JOB.name not in tasks or kunit.host_supports(node.host, node.caps)


def choose(plan, nodes, run, parallel):
    node = next((candidate for candidate in nodes if can_run(plan, candidate, run.tasks)), None)
    if node is None:
        missing = sorted(tool for tool in getattr(plan, "required_tools", ())
                         if not any(n.caps["tools"].get(tool) for n in nodes))
        detail = f"missing tools: {', '.join(missing)}" if missing else "see hosts.json"
        raise RuntimeError(f"no host can run the entire plan ({detail})")
    node.assignment = run
    node.width = plan.width(run.jobs, parallel, node.host.cpus)
    return node


def probe_checkout(node, binding, names):
    result = sp.run(node.command("_probe_checkout", node.remote, binding, *names),
                    capture_output=True, timeout=SETUP_TIMEOUT)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "test probe failed")
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or set(data) != set(names):
        raise ValueError("incomplete project command probes")
    return data


def probe_scans(node, project, scans, inventory):
    """Check selected dependencies in the candidate workspace before committing the plan."""
    args = sorted(scans)
    overrides = discovery.overrides(inventory, scans)
    cmd = node.command("_probe_scans", node.remote, project, *args, json.dumps(overrides))
    result = sp.run(cmd, capture_output=True, timeout=SETUP_TIMEOUT)
    (node.folder / "probe.json").write_bytes(result.stdout)
    (node.folder / "probe.stderr").write_bytes(result.stderr)
    if not result.stdout:
        raise ValueError(f"OSA-K probe failed: {result.stderr.decode(errors='replace').strip()}")
    data = json.loads(result.stdout)
    discovery.verify_probe(data, scans, inventory, result.returncode)
    return {name: dict(observed_sha256=row["observed_sha256"], deferred=row["deferred"])
            for name, row in data["analyzers"].items()}


def confirm_environment(repo, folder, receipt, project, host, required):
    """Compare live observations on the assigned worker without running a build."""
    checks = project.checks
    inventory = receipt.get("osa_k_project")
    plan = checks.plan(project.name, inventory)
    run = plan.resolve(receipt["options"]["only"])
    components = run.coverage.required(required)
    selected = run.rows(read_object(folder / "summary.json")["stages"], components)
    names = {row["name"] for row in selected}
    scans = run.scans & names
    checkout = [n for n in run.commands if n in names and checks.commands[n].hooks.checkout_probe]
    if not scans and not checkout:
        return
    kit = scans
    drivers = analyzers.analyzer_source() if kit else None
    if drivers and drivers.commit != receipt["osa_k"]:
        raise ValueError("changed OSA-K revision")
    source = Source(repo, receipt["head"], receipt["snapshot"])
    binding = assignment_key(project)
    base, prefix = environment(host)
    previous = receipt["remote"] if scans else None
    with (tempfile.TemporaryDirectory(prefix="ori-reprobe-") as tmp,
          workspace(host.target, base, previous=previous) as remote):
        node = Node(host, Path(tmp), remote, prefix, {})
        binary = build_runner(node.folder / "ori-check", project)
        sync("-a", "--", binary, f"{host.target}:{remote}/ori-check")
        send = prepare_transfer(source, node.folder / "packs", drivers=drivers)
        send(node, threading.Event(), receipt["options"]["timeout"])
        if checkout and probe_checkout(node, binding, checkout) != {
            n: receipt["checkout_probe"][n] for n in checkout
        }:
            raise ValueError("changed checkout test dependencies")
        if not scans:
            return
        current = probe_scans(node, binding, scans, inventory)
        if current != {name: receipt["observations"][name] for name in scans}:
            raise ValueError("changed OSA-K observations")
        if run.shared:
            producer = folder / run.shared.stage
            jobs = {row["name"]: row["jobs"] for row in selected
                    if row["name"] in run.shared.consumers}
            config = node.folder / "inputs.json"
            build_jobs = next(row["jobs"] for row in selected if row["name"] == run.shared.stage)
            dump(config, dict(owner=run.shared.producer, jobs=jobs, build_jobs=build_jobs,
                              build_variables=inventory["build_variables"],
                              overrides=discovery.overrides(inventory, scans)))
            sync("-a", "--", config, producer / "shared.json", producer / analyzers.DB_NAME,
                 producer / "export.json",
                 f"{host.target}:{remote}/")
            cmd = node.command("_reprobe", remote, binding)
            result = sp.check_output(cmd, timeout=SETUP_TIMEOUT)
            saved = {row["name"]: row["compiler_observation"] for row in selected
                     if row["name"] in jobs}
            if json.loads(result) != saved:
                raise ValueError("changed compiler environment")


def collect(node, meta, options, out, stop, record):
    target = node.host.target
    run = node.assignment
    expected = run.stages
    issues = []
    seen = {}
    downloads = {}
    copier = concurrent.futures.ThreadPoolExecutor(1)
    try:
        cfg = dict(meta, plan=run.describe(), options=options, container=bool(node.prefix),
                   assigned=run.tasks)
        dump(node.folder / "input.json", cfg)
        sync("-a", "--", node.folder / "input.json", f"{target}:{node.remote}/")
        if stop.is_set():
            raise InterruptedError("cancelled during transfer")
        # Live downloads overlap the worker. Only the remaining transfer
        # and cleanup after the connection closes count as collection time.
        node.timer.switch("worker")
        with sp.Popen(
            node.command("_worker", node.remote),
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        ) as proc:
            # Each stage can wait once for admission, then run for one timeout.
            # Only a new completion earns another budget. The scheduler prints
            # heartbeats even when every pending job is stuck.
            idle_limit = 2 * options["timeout"] + SETUP_TIMEOUT
            last_progress = time.monotonic()
            finished = threading.Event()

            def watch():
                while not finished.wait(0.5):
                    if proc.poll() is not None:
                        return
                    if stop.is_set():
                        break
                    if time.monotonic() - last_progress >= idle_limit:
                        issues.append(f"{target}: worker idle timeout after {idle_limit}s")
                        break
                # Also bound shutdown on Ctrl+C, stream errors and premature EOF.
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                try:
                    proc.wait(timeout=SETUP_TIMEOUT)
                except sp.TimeoutExpired:
                    issues.append(f"{target}: worker did not exit after closing stdin")
                    proc.kill()

            watcher = threading.Thread(target=watch)
            watcher.start()
            try:
                # Unblock the writer before waiting for shutdown on a local I/O error.
                console = node.folder / "console.log"
                with proc.stdout as output, console.open("w", buffering=1) as log:
                    for line in output:
                        log.write(line)
                        if line.startswith("@ori-check "):
                            row = json.loads(line[len("@ori-check ") :])
                            name = row["name"]
                            if name not in expected or name in seen:
                                issues.append(f"{target}: unexpected or duplicate row {name}")
                                continue
                            seen[name] = row
                            last_progress = time.monotonic()
                            record(target, row)
                            if row.get("log"):
                                # Preserve completed evidence while the other stages run.
                                downloads[name] = copier.submit(
                                    sync,
                                    "-az",
                                    "--",
                                    f"{target}:{node.remote}/reports/{name}/",
                                    str(node.folder / name) + "/",
                                )
                            say(f"{row['state']:9} {name:20} {target}  {row.get('reason', '')}")
            finally:
                finished.set()
                watcher.join()
                rc = proc.wait()
        node.timer.switch("collect")
        copier.shutdown()
        if rc not in {0, 1}:
            issues.append(f"{target}: worker connection or process lost (exit {rc})")
        if rc == 255:
            return issues
        sync("-az", "--",
             f"{target}:{node.remote}/reports/", str(node.folder) + "/")
        final = json.loads((node.folder / "summary.json").read_bytes())
        node.runtime = {key: final[key] for key in (
            "seconds", "setup_seconds", "jobs", "parallel", "sampled_peak_memory_bytes"
        ) if key in final}
        if final["state"] == "ERROR":
            console = (node.folder / "console.log").relative_to(out)
            raise RuntimeError(f"worker failed: {final['reason']} (see {console})")
        if final.get("snapshot") != meta["snapshot"]:
            raise ValueError("worker snapshot mismatch")
        # A normal nonzero exit is already represented by the failed stages.
        if not run.matches(final["stages"]):
            issues.append(f"{target}: final stage inventory mismatch")
        failed = any(row["state"] != "PASS" for row in final["stages"])
        if (rc, final["state"]) != ((1, "FAIL") if failed else (0, "PASS")):
            issues.append(f"{target}: worker result {final['state']} (exit {rc})")
        for row in final["stages"]:
            name = row["name"]
            if name not in expected:
                issues.append(f"{target}: {name}: {row.get('reason', 'unexpected stage')}")
                continue
            if seen.get(name) != row:
                issues.append(f"{target}: {name}: inconsistent live and final result")
            seen[name] = row
            stage = node.folder / name
            if stage.is_dir():
                stage.rename(out / name)
            record(target, row)
    except (OSError, ValueError, RuntimeError, sp.SubprocessError, KeyError) as err:
        issues.append(f"{target}: {err}")
    finally:
        node.timer.switch("collect")
        copier.shutdown()
        node.release(issues)
        for name in expected:
            if name not in seen:
                try:
                    record(target, dict(name=name, state="INCOMPLETE",
                                        reason="no completion received", examples=[]))
                except OSError as err:
                    issues.append(f"{target}: could not record {name}: {err}")
        for name, transfer in downloads.items():
            stage = node.folder / name
            if stage.is_dir() and not transfer.exception() and not (out / name).exists():
                stage.rename(out / name)
    return issues


def retain_repair_source(source, tmp, out):
    packs = tmp / "packs"
    if (packs / "manifest.json").is_file():
        shutil.move(str(packs), out / "repair-packs")
    else:
        write_packs(source, out / "repair-packs")


def resolve_snapshot(project, source, tmp, only, meta):
    """Plan without executing the project's checks locally."""
    checks = project.checks
    drivers = None
    policy = checks.plan(project.name)
    if policy.needs_drivers(only):
        drivers = analyzers.analyzer_source()
        meta["osa_k"] = drivers.commit
    if policy.needs_scans(only):
        inventory, meta["osa_k_config"] = analyzers.discover(
            project.name, source, drivers, tmp / "discovery", config_dir=project.config_dir)
        meta["osa_k_project"] = analyzers.resolve_scans(
            project, inventory, drivers.repo, tmp / "discovery", only)
    plan = checks.plan(project.name, meta.get("osa_k_project"))
    run = plan.resolve(only)
    meta["plan"] = run.describe()
    return plan, run, drivers


def with_target(args, root, out, *, project, revision=None, timer=None):
    started_at_ns = time.time_ns()
    timer = timer or Timeline()
    timer.switch("plan")
    profile, hosts, parallel = load_profile(args)
    issues, unavailable, rows, expected, owners = [], {}, {}, [], {}
    options = dict(
        only=args.only,
        timeout=args.timeout,
        parallel=parallel,
    )
    meta = dict(
        started_at_ns=started_at_ns,
        project=project.name,
        binding=assignment_key(project),
        profile=profile,
        checkout=str(root),
        configured_hosts=host_settings(hosts),
        ref=args.ref,
        transport="rsync",
        schema=SCHEMA,
        options=options,
    )
    stop = threading.Event()
    selected = None

    def record(target, row):
        rows[row["name"]] = dict(row, host=target)
        dump(out / "progress.json",
             dict(expected=expected, owners=owners, stages=list(rows.values())))

    with (tempfile.TemporaryDirectory(prefix="ori-check-send-") as tmp,
          contextlib.ExitStack() as repair):
        tmp = Path(tmp)
        source = select_source(root, args.ref, tmp / "src", revision=revision)
        meta.update(
            head=source.head,
            snapshot=source.commit,
            tree=git(source.repo, "rev-parse", source.commit + "^{tree}").decode().strip(),
            working_changes=os.fsdecode(
                git(
                    source.repo,
                    "diff",
                    "--ignore-submodules=none",
                    "--name-status",
                    source.head,
                    source.commit,
                )
            ).splitlines(),
            execution_sha256=runner_digest(project),
        )
        for key, path in project.checks.gitlinks.items():
            meta[key] = git(source.repo, "rev-parse", f"{source.commit}:{path}").decode().strip()
        if source.commit != source.head:
            # Even discovery can fail on a worktree edit to a policy or model.
            dump(out / "input.json", meta)
            repair.callback(retain_repair_source, source, tmp, out)
            project.validate_revision(source.repo, source.commit)
        if not project.osak_only:
            meta["base"] = args.base
        plan, run, drivers = resolve_snapshot(project, source, tmp, args.only, meta)
        if drivers:
            say(f"vendor/osa-k {drivers.commit}")
        if run.guest:
            options["kunit_backend"] = "qemu"
        dump(out / "input.json", meta)
        expected = run.stages
        available = {}
        send = None
        stack = contextlib.ExitStack()

        @cache
        def runner():
            # Multiple host probes share the first transfer's exact assignment.
            return build_runner(tmp / "ori-check", project)

        try:
            for i, host in enumerate(hosts):
                folder = out / "hosts" / str(i)
                folder.mkdir(parents=True)
                candidate = contextlib.ExitStack()
                try:
                    if stop.is_set():
                        raise InterruptedError("cancelled during host selection")
                    timer.switch("host")
                    n = prepare(candidate, host, folder, runner, run, meta["binding"])
                    available[host.target] = n.caps
                    choose(plan, [n], run, parallel)
                    n.caps["environment"] = environment_key(host, project.checks)
                    if send is None:
                        timer.switch("pack")
                        send = prepare_transfer(source, tmp / "packs", drivers=drivers)
                    timer.switch("upload")
                    send(n, stop, options["timeout"])
                    probes = [name for name in run.commands
                              if project.checks.commands[name].hooks.checkout_probe]
                    if probes:
                        timer.switch("probe")
                        meta["checkout_probe"] = probe_checkout(n, meta["binding"], probes)
                    if run.scans:
                        timer.switch("probe")
                        meta["observations"] = probe_scans(
                            n, meta["binding"], run.scans, meta["osa_k_project"])
                except (OSError, ValueError, RuntimeError, sp.SubprocessError) as err:
                    unavailable[host.target] = str(err)
                    try:
                        candidate.close()
                    except (OSError, RuntimeError) as cleanup:
                        issues.append(str(cleanup))
                    say(f"Unavailable {host.target}: {err}")
                    continue
                except BaseException:
                    candidate.close()
                    raise

                n.guardian = candidate
                stack.callback(n.release, issues)
                selected = n
                break
            dump(out / "hosts.json", dict(available=available, unavailable=unavailable))
            timer.switch("host")
            if selected is None:
                raise RuntimeError("no host can run the entire plan (see hosts.json)")
            selected.timer = timer
            host = selected.host
            host_options = dict(options, jobs=host.cpus, ram_gib=host.ram_gib,
                                reserve_gib=host.reserve_gib, parallel=selected.width)
            if run.guest:
                host_options.update(guest_cpus=host.guest_cpus, memory=host.guest_mib)
            assignment = dict(target=host.target, remote=selected.remote, options=host_options)
            dump(out / "assignment.json", assignment)
            meta["harness_sha256"] = hashlib.sha256(runner().read_bytes()).hexdigest()
            meta.update(target=host.target, remote=selected.remote, kernel=selected.caps["kernel"],
                        environment=selected.caps["environment"])
            dump(out / "input.json", meta)
            owners = dict.fromkeys(run.stages, host.target)
            dump(out / "progress.json", dict(expected=expected, owners=owners, stages=[]))
            say(f"Snapshot {meta['snapshot']} | profile {profile} | {host.target}")
            # Let the worker flush partial invocations before closing its workspace.
            with contextlib.ExitStack() as signals:
                if threading.current_thread() is threading.main_thread():
                    previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
                    signals.callback(signal.signal, signal.SIGINT, previous)
                timer.switch("upload")
                issues.extend(collect(selected, meta, host_options, out, stop, record))
            if stop.is_set():
                issues.append("interrupted")
        except KeyboardInterrupt:
            stop.set()
            issues.append("interrupted")
        except (OSError, ValueError, RuntimeError, sp.SubprocessError) as err:
            issues.append(str(err))
        finally:
            try:
                stack.close()
            except (OSError, RuntimeError) as err:
                issues.append(str(err))
        for name in expected:
            if name not in rows:
                record(
                    owners.get(name),
                    dict(
                        name=name,
                        state="INCOMPLETE",
                        examples=[],
                        reason="no completion received" if name in owners else "not assigned",
                    ),
                )
        timer.switch("verify")
        # Check after both transfers and all moves, including cross-stage references.
        for row in rows.values():
            missing = [path for path in stage_artifacts(row) if not (out / path).is_file()]
            if missing:
                row["evidence_lost"] = True
                row["missing_artifacts"] = missing
        stages = [rows[name] for name in expected]
        scope = plan.coverage.scope(args.only)
        report = dict(
            schema=SCHEMA,
            input_sha256=input_id(meta),
            project=project.name,
            started_at_ns=started_at_ns,
            scope=scope,
            target=meta.get("target", ""),
            **outcome(run, stages, scope, issues),
            unavailable=unavailable,
            stages=stages,
            expected=expected,
            head=meta["head"],
            snapshot=meta["snapshot"],
            profile=profile,
            kernel=selected.caps["kernel"] if selected else None,
        )
        if not issues:
            try:
                verify_collected(source.repo, out, report, project=project, drivers=drivers)
            except (OSError, ValueError, TypeError, KeyError, sp.CalledProcessError) as err:
                issues.append(f"cannot verify collected report: {err}")
            report.update(outcome(run, stages, scope, issues))
        dump(out / "progress.json", dict(expected=expected, owners=owners, stages=stages))
        stats = statistics(selected.runtime if selected else {}, stages)
        stats["stage_bytes"] = collected_bytes(out, expected)
        report["seconds"], stats["phases_seconds"] = timer.finish()
        report["statistics"] = stats
        dump(out / "summary.json", report)
        if report["state"] == "PASS":
            repair.pop_all()
        say(f"{overview(out, report)} | {report['seconds']:.1f}s | {out / 'report.txt'}")
        return 130 if stop.is_set() else int(report["state"] != "PASS")
