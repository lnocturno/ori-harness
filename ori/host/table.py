"""Host views for one-shot output and live updates."""

import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from rich.console import Group
from rich.live import Live

from ori.ui.console import console, context, link, text
from ori.ui.status import mark, outcome
from ori.ui.table import grid


def display_config(result):
    out = console()
    size = result["kunit"]
    context(out, ("Config", result["config"]))
    context(out, ("Default host", result["default_host"]),
            ("KUnit VM", f"{size['cpus']} vCPUs · {size['memory_gib']} GiB"))
    rows = []
    for host in result["hosts"]:
        style = "ready" if host["name"] == result["default_host"] else "label"
        limits = host["systemd"]
        rows.append((text(host["name"], style), host["target"],
                     limits.get("CPUQuota", "auto"), limits.get("MemoryMax", "auto"),
                     limits.get("CPUWeight", 100)))
    headers = ("Host", "SSH target", "CPUQuota", "MemoryMax", "CPUWeight")
    out.print(grid(headers, rows, right=(2, 3, 4), width=out.width))
    out.print(text("Per run · 100% = 1 CPU · CPUWeight sets relative priority", "muted"))


def duration(seconds):
    if seconds is None:
        return "—"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


def number(value):
    return "-" if value is None else f"{value:.1f}"


def gib(value):
    return number(value / 2**30 if value is not None else None)


def pressure(values):
    return "/".join(number(values.get(key)) for key in ("cpu", "memory", "io"))


def cpu_meter(host, width):
    total = host["cpus"]
    busy = host["busy_cpus"]
    if busy is None:
        return f"-/{total}"
    if width < 92:
        return f"{busy:.1f}/{total}"
    filled = round(10 * busy / total)
    meter = text("█" * filled, "running")
    meter.append(text("░" * (10 - filled), "muted"))
    meter.append(f" {busy:.1f}/{total}")
    return meter


def status_frame(frame, width):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(frame["at"]))
    hosts, runs, stages = [], [], []
    for host in frame["hosts"]:
        name = host["name"]
        if host["state"] != "ONLINE":
            hosts.append((name, mark(host["state"], full=True), "—", "—", "—", "—", "—"))
            continue
        work = host["runs"]
        counted = not host["missing"] and all(r["cpus"] is not None for r in work)
        ori = sum(r["cpus"] for r in work) if counted else None
        checks = sum(r["kind"] == "check" for r in work)
        counts = f"{checks}/{len(work) - checks}"
        if host["missing"]:
            counts += f" + {host['missing']} unknown"
        ram = f"{gib(host['available_bytes'])}/{gib(host['memory_bytes'])}"
        disk = "—" if "disk_error" in host else (
            f"{gib(host['disk_free_bytes'])}/{gib(host['disk_total_bytes'])}")
        hosts.append((name, cpu_meter(host, width), number(ori), ram, disk,
                      pressure(host["pressure"]), counts))
        for run in sorted(work, key=lambda r: -r["seconds"]):
            finished = run["finished"]
            detail = frame["details"]
            active = [f"{state} {stage}" for stage, state in finished.items() if state != "PASS"]
            names = [s["name"] for s in run["stages"]]
            active.extend(names[:3])
            if len(names) > 3:
                active.append(f"+{len(names) - 3}")
            revision = run["snapshot"][:8]
            if detail:
                revision += " " + run["id"].split(".")[-1]
                if run["ref"] and run["ref"] != run["snapshot"]:
                    revision += f" ({run['ref']})"
            runs.append((name, run["project"], run["kind"], revision, duration(run["seconds"]),
                         number(run["cpus"]), gib(run["memory_bytes"]),
                         f"{len(finished)}/{run['total']}", ", ".join(active) or "-"))
            if detail:
                for stage in run["stages"]:
                    stages.append((run["project"], run["id"].split(".")[-1], stage["name"],
                                   stage["jobs"], number(stage["cpus"]),
                                   number(stage["average_cpus"]), gib(stage["memory_bytes"]),
                                   duration(stage["seconds"])))
    blocks = [text(f"Hosts   {stamp}", "heading"),
              grid(("Host", "Busy CPU", "ORI CPU", "RAM GiB", "Disk GiB", "PSI % CPU/Mem/IO",
                    "Check/OSA-K"), hosts, right=range(2, 7), width=width)]
    if frame["details"]:
        for host in frame["hosts"]:
            if "error" in host:
                blocks.append(text(f"{host['target']} · {host['error']}", "warning"))
            if "disk_error" in host:
                blocks.append(text(f"/var/tmp · {host['disk_error']}", "warning"))
    if runs:
        headers = ("Host", "Project", "Kind", "Snapshot", "Elapsed", "CPU", "GiB", "Done", "Active")
        blocks.extend(["", grid(headers, runs, right=(4, 5, 6, 7), width=width)])
    if stages:
        headers = ("Project", "Run", "Stage", "Jobs", "CPU now", "Avg", "GiB", "Elapsed")
        blocks.extend(["", grid(headers, stages, right=(3, 4, 5, 6, 7), width=width)])
    if frame["recent"]:
        blocks.extend(["", text("Recent local reports · ori host stats --runs", "heading"),
                       run_table(frame["recent"], width)])
    return Group(*blocks)


def run_table(items, width):
    rows = []
    for row in items:
        end = time.strftime("%m-%d %H:%M", time.localtime(row["finished_at"]))
        snapshot = link(text(row["snapshot"][:8], "link"), Path(row["report"]).as_uri())
        rows.append((end, row["project"], row["scope"], snapshot, row["target"],
                     outcome(row["state"]), duration(row["seconds"]),
                     ", ".join(row["failed_stages"])))
    headers = ("Finished", "Project", "Kind", "Snapshot", "Target", "Result", "Elapsed", "Failed")
    return grid(headers, rows, right=(6,), width=width)


def display_status(frame):
    out = console()
    out.print(status_frame(frame, out.width))


@contextmanager
def watch():
    out = console()
    if not out.is_terminal:
        yield display_status
        return
    with Live(console=out, auto_refresh=False, redirect_stdout=False,
              redirect_stderr=False) as live:
        yield lambda frame: live.update(status_frame(frame, out.width), refresh=True)


def display_stages(out, project, scope, stages):
    out.print(text(f"{project} · {scope} · stages in successful runs", "heading"))
    if not stages:
        out.print(text("No stage timings available.", "muted"))
        return
    rows = []
    partial = False
    for stage in stages:
        queue = stage["median_queue_seconds"]
        cpu = stage["median_average_cpus"]
        peak = stage["peak_memory_bytes"]
        partial |= min(stage["cpu_samples"], stage["memory_samples"]) < stage["count"]
        rows.append((stage["name"], stage["jobs"], stage["count"],
                     number(stage["p50"]), number(stage["p95"]),
                     number(queue * 1000 if queue is not None else None),
                     f"{cpu:.2f}" if cpu is not None else "—",
                     f"{peak / 2**30:.2f}" if peak is not None else "—"))
    headers = ("Stage", "Jobs", "Runs", "P50 s", "P95 s", "Queue ms", "Avg CPU", "Peak GiB")
    out.print(grid(headers, rows, right=range(1, 8), width=out.width))
    if partial:
        out.print(text("Partial CPU or memory counters. See --json for sample counts.", "warning"))


def display_groups(out, groups, stages):
    plans = Counter((g["project"], g["scope"]) for g in groups)
    rows, costs, loads, details = [], [], [], []
    for group in groups:
        project, scope = group["project"], group["scope"]
        if scope == "selected" or plans[project, scope] > 1:
            scope += "/" + ",".join(group["plan"])
        states = f"{group['passed']}/{group['failed']}/{group['incomplete']}"
        last = ", ".join(f"{k} {v}" for k, v in group["last_stages"].items())
        cost = group["cpu_hours"]
        rows.append((project, scope, states, *(duration(group[k]) for k in ("p50", "p90", "p95")),
                     duration(group["after_failure_seconds"])))
        costs.append((project, scope, number(group["median_average_cpus"]),
                      gib(group["peak_memory_bytes"]), f"{cost:.2f}" if cost is not None else "—",
                      f"{group['measured']}/{group['count']}", last or "—"))
        if any(row["load"] != "alone" for row in group["by_load"]):
            for row in group["by_load"]:
                ratio = f"{row['ratio']:.2f}x" if row["ratio"] is not None else "—"
                loads.append((project, scope, row["load"], row["count"], duration(row["p50"]),
                              duration(row["p90"]), ratio))
        if stages:
            details.append((project, scope, group["stages"]))
    for headers, data in (
        (("Pass/fail/inc", "P50", "P90", "P95", "After fail"), rows),
        (("Avg CPU", "Peak GiB", "CPU-h", "Covered", "Last (PASS)"), costs),
        (("Other runs", "Pass", "P50", "P90", "Vs alone"), loads),
    ):
        if data:
            fields = ("Project", "Scope", *headers)
            out.print(grid(fields, data, right=range(2, len(fields)), width=out.width))
            out.print()
    for project, scope, steps in details:
        display_stages(out, project, scope, steps)
        out.print()


def display_stats(result, hourly, stages):
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(result["since"]))
    out = console()
    context(out, ("Since", since), ("Project", result["project"]), ("Runs", str(result["count"])),
            ("Run times", "mm:ss"), ("Percentiles", None if "runs" in result else "PASS only"))
    failures = result["discovery_errors"]
    for error in failures:
        out.print(text(f"Cannot read local reports at {error}", "warning"))
    invalid = result["skipped"] - len(failures)
    if invalid:
        out.print(text(f"Skipped {invalid} invalid or unsupported telemetry records.", "warning"))
    if "runs" in result:
        if result["runs"]:
            out.print(run_table(result["runs"], out.width))
        elif not failures:
            out.print(text("No matching local reports.", "muted"))
        return
    out.print(text("Local reports · ori host stats --runs", "muted"))
    if not result["hosts"] and not failures:
        out.print(text("No matching telemetry. A fresh check or scan records new runs.", "muted"))
    for host in result["hosts"]:
        out.print(text(host["target"], "heading"),
                  text("· available RAM and free disk in GiB", "muted"))
        saturated = host["saturated_samples"] if host["samples"] else "—"
        totals = (duration(host["active_seconds"]), duration(host["concurrent_seconds"]),
                  host["peak_runs"], host["samples"], number(host["busy_percent"]), saturated,
                  gib(host["minimum_available_bytes"]), gib(host["minimum_disk_free_bytes"]),
                  pressure(host["pressure"]))
        headers = ("Active", "Overlap", "Peak runs", "Samples", "Busy %", "≥90%", "Min RAM",
                   "Min disk", "PSI % CPU/Mem/IO")
        out.print(grid(headers, [totals], right=range(9), width=out.width))
        if host["disk_samples"] < host["samples"]:
            out.print(text(f"Disk readings in {host['disk_samples']}/{host['samples']} samples",
                           "warning"))
        if host["damaged_samples"]:
            count = host["damaged_samples"]
            out.print(text(f"Unreadable host samples skipped: {count}", "warning"))
        budgets = defaultdict(list)
        for group in host["groups"]:
            guest = group["kunit"]
            vm = f"{guest['cpus']} vCPUs · {guest['memory_gib']} GiB" if guest else ""
            key = group["cpu_percent"], group["memory_bytes"], group["cpu_weight"], vm
            budgets[key].append(group)
        for (cpu, memory, weight, vm), groups in budgets.items():
            out.print()
            budget = f"{cpu / 100:g} CPUs · {gib(memory)} GiB · weight {weight}" if cpu else "—"
            context(out, ("Run budget", budget), ("KUnit VM", vm))
            display_groups(out, groups, stages)
        if hourly and host["hours"]:
            out.print(text("Host measurements during checks and scans", "heading"))
            headers = ("Hour", "Samples", "Busy %", "≥90%", "Min RAM", "Min disk",
                       "PSI % CPU/Mem/IO")
            samples = [(row["hour"], row["samples"], number(row["busy_percent"]),
                        row["saturated_samples"], gib(row["minimum_available_bytes"]),
                        gib(row["minimum_disk_free_bytes"]), pressure(row["pressure"]))
                       for row in host["hours"]]
            out.print(grid(headers, samples, right=range(1, 7), width=out.width))
        out.print()
