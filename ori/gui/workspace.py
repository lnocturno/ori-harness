"""Read the workstation through a fixed set of views. Requests never supply CLI arguments."""

import json
import sqlite3
import subprocess
import threading
import time
from dataclasses import asdict
from pathlib import Path

from ori.check import telemetry
from ori.check.hosts import config_path, load_config
from ori.cli import execute, parse_args
from ori.common.git import CheckBlocked, CheckError
from ori.delegate import jobs as delegation
from ori.gui import revision
from ori.host import doctor as host_doctor
from ori.host import history, stats
from ori.host import live as host_live
from ori.investigation.cli import recent_runs
from ori.journal import query
from ori.project import inventory


def fields(row, *keys):
    return {key: row[key] for key in keys if key in row}


def local(*args):
    result = execute(parse_args([*args, "--json"]))
    if result.get("errors") and result["status"] in ("FAIL", "BLOCKED"):
        raise CheckBlocked(result["errors"][0])
    return result


def installed(*args):
    """Check the installed command and its links even when serving from another worktree."""
    response = subprocess.run(["ori", *args], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=30)
    if not response.stdout:
        raise CheckBlocked("No response from the installed ori command")
    return json.loads(response.stdout)


def issues(rows, phone):
    keys = ("component", "stage", "requirement", "project", "state")
    return [fields(row, *keys) if phone else row for row in rows]


def projects(phone):
    targets = inventory.targets(None)
    profiles = inventory.overview(targets, extended=True)["projects"]
    try:
        diagnostic = installed("project", "doctor", "--json")
    except (OSError, ValueError, subprocess.SubprocessError, CheckBlocked):
        diagnostic = {}
    incomplete = "projects" not in diagnostic
    rows = []
    for target in targets:
        name, entry = target.name, target.entry
        profile = profiles[name]
        health = diagnostic.get("projects", {}).get(name, {})
        # The installed doctor can read a different registry or adapter from this worktree.
        identity = ("repository", "ref", "forge", "adapter_digest",
                    "review", "review_existing", "autofix")
        if (fields(health, *identity) != fields(profile, *identity)
                or set(health.get("capabilities", ())) != set(profile.get("capabilities", ()))):
            health = {}
            incomplete = True
        row = fields(profile, "ref", "forge", "adapter", "capabilities", "skills", "lint",
                     "report_language", "review_language", "osak")
        row.update(name=name, review=entry.review, review_existing=entry.review_existing,
                   autofix=entry.autofix, state=health.get("status", "UNKNOWN"),
                   revision=health.get("revision"), readiness=health.get("readiness", {}),
                   checks=[fields(step, "name", "component", "after", "executor")
                           for step in profile.get("checks", [])],
                   issues=issues(health.get("issues", []), phone))
        if profile.get("error"):
            row.update(state="BLOCKED", error="Cannot read checkout" if phone else profile["error"])
        if not phone:
            row.update(fields(profile, "repository", "origin"))
        rows.append(row)
    return dict(rows=rows, installation=diagnostic.get("installation", {}), incomplete=incomplete)


def skills(phone):
    catalog = installed("project", "skills", "--json")
    return dict(rows=[fields(s, "name", "state", "group", "description")
                      for s in catalog["skills"]], incomplete=bool(catalog["errors"]))


def hosts(phone):
    return host_list(phone, load_config(config_path()))


def host_list(phone, config):
    names = {h.target: h.name for h in config.hosts.values()}
    recent = history.recent(names, limit=30)
    rows = []
    for host in config.hosts.values():
        row = dict(name=host.name, host_id=revision(host.target),
                   default=host.name == config.default_host,
                   limits=host.systemd, kunit=config.kunit,
                   recent=[fields(r, "project", "snapshot", "scope", "state", "seconds",
                                  "finished_at") for r in recent if r["target"] == host.target][:4])
        if not phone:
            row["target"] = host.target
        rows.append(row)
    return dict(rows=rows, revision=revision(asdict(config)))


def live(phone, config):
    args = parse_args(["host", "status", "--json"])
    frame = host_live.sample(args, config.hosts.values())
    rows = []
    for item in frame["hosts"]:
        row = fields(item, "name", "state", "cpus", "busy_cpus", "memory_bytes", "available_bytes",
                     "disk_free_bytes", "disk_total_bytes", "missing")
        if not phone:
            row.update(fields(item, "error", "disk_error"))
        row["runs"] = [
            dict(fields(run, "project", "snapshot", "seconds", "kind", "total"),
                 finished=len(run["finished"]), stages=[s["name"] for s in run["stages"]])
            for run in item.get("runs", [])
        ]
        rows.append(row)
    return dict(rows=rows, incomplete=frame["status"] != "PASS")


def doctor(phone, config):
    args = parse_args(["host", "doctor", "--json"])
    report = host_doctor.inspect(args, config, config.hosts.values())
    rows = [dict(fields(h, "name", "runtime", "access", "projects"),
                 issues=issues(h["issues"], phone))
            for h in report["hosts"]]
    return dict(rows=rows, incomplete=report["status"] == "INCOMPLETE")


def host_names():
    try:
        return {h.target: h.name for h in load_config(config_path()).hosts.values()}
    except (OSError, ValueError, CheckBlocked, CheckError):
        return {}


def host_label(names, target, phone):
    if target in names:
        return names[target]
    if phone:
        return "Unknown · " + revision(target)[:12]
    return f"{target} (retired)" if target in names.values() else target


def usage(phone):
    report = local("host", "stats", "--since", "7d")
    names = host_names()
    rows = []
    for host in report["hosts"]:
        row = fields(host, "active_seconds", "concurrent_seconds", "peak_runs", "busy_percent",
                     "minimum_available_bytes", "minimum_disk_free_bytes", "samples")
        row["name"] = host_label(names, host["target"], phone)
        row["host_id"] = revision(host["target"])
        row["groups"] = [fields(g, "project", "scope", "count", "failed", "passed", "p50",
                                "p95", "peak_memory_bytes", "cpu_percent", "memory_bytes",
                                "plan", "cpu_weight", "kunit")
                         for g in host["groups"]]
        rows.append(row)
    return dict(rows=rows, incomplete=report["status"] != "PASS", skipped=report["skipped"])


def run_stage(stage, run_state):
    state = stage["state"]
    if state == "PASS" and run_state == "INCOMPLETE":
        # A worker's success alone cannot establish that its artifacts arrived.
        state = stage.get("verdict", "UNKNOWN")
    if not all(isinstance(value, str) and value for value in (stage["name"], state)):
        raise ValueError("invalid run stage")
    for key in ("run_seconds", "peak_memory_bytes"):
        stats.optional(stage.get(key))
    if "jobs" in stage and (type(stage["jobs"]) is not int or stage["jobs"] < 1):
        raise ValueError("invalid stage jobs")
    return dict(fields(stage, "name", "run_seconds", "jobs", "peak_memory_bytes"), state=state)


def runs(phone):
    """Keep the seven-day report index independent of host connectivity."""
    hosts_by_target = host_names()
    rows = []
    now = time.time()
    skipped = 0

    def unreadable(path, error):
        nonlocal skipped
        skipped += 1

    for path in history.folders(on_error=unreadable):
        try:
            record = telemetry.read(path)
            if not now - 7 * 86400 <= record["started_at"] <= now:
                continue
            row = history.summary(record, path)
            target = row.pop("target")
            row["host"] = host_label(hosts_by_target, target, phone)
            row["host_id"] = revision(target)
            row["id"] = path.parent.name
            row["stages"] = [run_stage(s, row["state"]) for s in record["stages"]]
            if phone:
                del row["report"]
            rows.append(row)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            skipped += 1
    rows.sort(key=lambda r: r["finished_at"], reverse=True)
    return dict(rows=rows, skipped=skipped)


def storage(phone):
    data = local("storage") if phone else local("storage", "--paths")
    rows = [*data["projects"], dict(name="Shared", **data["shared"])]
    return dict(rows=rows, total=data["bytes"], incomplete=bool(data["errors"]))


def metrics(phone):
    data = local("journal", "stats", "--source", "review")
    dispatch = fields(data["dispatch"], "attempts", "interrupted", "blocked", "measured")
    return dict(rows=[dict(name=name, **stats) for name, stats in data["roles"].items()],
                reviews=data["reviews"], dispatch=dispatch)


def journal(phone):
    findings, pending, incomplete = query.backlog()
    rows = []
    for state, items in (("open", findings), ("pending", pending)):
        for item in items:
            row = fields(item, "project", "priority", "title", "source")
            rows.append(dict(row, state=state, id=item["project"] + ":" + item["id"]))
    return dict(rows=rows, incomplete=incomplete)


def jobs(phone):
    rows = []
    incomplete = False
    for kind in ("Audit", "Triage", "Fix", "Delegate"):
        try:
            if kind == "Delegate":
                items = delegation.overview(delegation.job_root(), include_completed=False)
            else:
                result = recent_runs(kind.lower(), 1, collect=False)
                incomplete |= result.get("incomplete", False)
                items = result["runs"]
            for item in items:
                incomplete |= item.get("status") == "unreadable"
                row = fields(item, "id", "status", "base", "ref", "mode", "updated",
                             "elapsed_seconds", "executor", "model", "controller")
                row.update(kind=kind, project=Path(item.get("repository") or "").name)
                rows.append(row)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, CheckBlocked, CheckError):
            incomplete = True
    return dict(rows=rows, incomplete=incomplete)


def more(phone):
    return dict(rows=[])


VIEWS = {"/workspace/" + reader.__name__: reader for reader in
         (projects, hosts, runs, usage, metrics, skills, storage, journal, jobs, more)}
PROBES = {"/workspace/live": live, "/workspace/doctor": doctor}
probe_lock = threading.Lock()


def read(path, phone):
    if path in PROBES:
        if not probe_lock.acquire(blocking=False):
            raise CheckBlocked("Host inspection is already running")
        try:
            config = load_config(config_path())
            data = PROBES[path](phone, config)
            data["inventory"] = host_list(phone, config)
        finally:
            probe_lock.release()
    else:
        data = VIEWS[path](phone)
    return dict(data, observed_at=int(time.time()))
