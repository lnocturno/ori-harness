"""Host views for one-shot output and live updates."""

import time
from contextlib import contextmanager

from rich.console import Group
from rich.live import Live

from ori.ui.console import console, context, text
from ori.ui.status import outcome
from ori.ui.table import grid


def limits(row):
    if not row:
        return "—"
    return f"{row['cpus'] or 'auto'}/{row['ram_gib'] or 'auto'}"


def guest(row):
    return f"{row['guest_cpus'] or '-'}/{row['guest_mib'] or '-'}"


def display_config(result):
    out = console()
    context(out, ("Config", result["config"]), ("Default", result["default"] or "—"))
    out.print(text("Limits and budgets in CPUs/GiB    Guest in vCPUs/MiB", "muted"))
    live = result["source"] == "live"
    headers = ("Host", "SSH target", "Limit", "Guest", "Live" if live else "Last seen",
               "Kernel" if live else "Report time")
    rows = []
    for host in result["hosts"]:
        facts = result["capacity"].get(host["target"])
        detail = "—"
        if facts:
            detail = facts["kernel"] if live else time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(facts["at"]))
        rows.append((host["name"], host["target"], limits(host), guest(host), limits(facts),
                     detail))
    out.print(grid(headers, rows, width=out.width))
    out.print()
    out.print(text("Routes in selection order   * default", "heading"))
    headers = ("Profile", "Parallel", "#", "Host", "SSH target", "Limit", "Guest",
               "Live budget" if live else "Est. budget")
    rows = []
    for profile in result["profiles"]:
        default = profile["name"] == result["default"]
        label = text(("* " if default else "  ") + profile["name"], "ready" if default else "label")
        for index, row in enumerate(profile["hosts"], 1):
            rows.append((label, profile["parallel"], index, row["name"], row["target"],
                         limits(row), guest(row), limits(row.get("budget"))))
    out.print(grid(headers, rows, right=(1, 2), width=out.width))
    for issue in result["issues"]:
        out.print(text(issue, "warning"))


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


def cpu_meter(host):
    total = host["cpus"]
    busy = host["busy_cpus"]
    if busy is None:
        return f"-/{total}"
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
        if "error" in host:
            hosts.append((name, text(host["error"], "warning"), "—", "—", "—", "—"))
            continue
        work = host["runs"]
        counted = not host["missing"] and all(r["cpus"] is not None for r in work)
        ori = sum(r["cpus"] for r in work) if counted else None
        checks = sum(r["kind"] == "check" for r in work)
        counts = f"{checks}/{len(work) - checks}"
        if host["missing"]:
            counts += f" + {host['missing']} unknown"
        ram = f"{gib(host['available_bytes'])}/{gib(host['memory_bytes'])}"
        hosts.append((name, cpu_meter(host), number(ori), ram, pressure(host["pressure"]), counts))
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
              grid(("Host", "Busy CPU", "ORI CPU", "Avail/total GiB", "PSI % CPU/Mem/IO",
                    "Check/OSA-K"), hosts, right=(2, 3, 4, 5), width=width)]
    if runs:
        headers = ("Host", "Project", "Kind", "Snapshot", "Elapsed", "CPU", "GiB", "Done", "Active")
        blocks.extend(["", grid(headers, runs, right=(4, 5, 6, 7), width=width)])
    if stages:
        headers = ("Project", "Run", "Stage", "Jobs", "CPU now", "Avg", "GiB", "Elapsed")
        blocks.extend(["", grid(headers, stages, right=(3, 4, 5, 6, 7), width=width)])
    if frame["recent"]:
        rows = []
        for row in frame["recent"]:
            end = time.strftime("%m-%d %H:%M:%S", time.localtime(row["finished_at"]))
            rows.append((end, row["target"], row["project"], row["scope"], row["snapshot"][:8],
                         outcome(row["state"]), duration(row["seconds"])))
        headers = ("Finished", "Target", "Project", "Kind", "Snapshot", "Result", "Elapsed")
        blocks.extend(["", text("Recent local reports", "heading"),
                       grid(headers, rows, right=(6,), width=width)])
    return Group(*blocks)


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


def display_stats(result, hourly):
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(result["since"]))
    out = console()
    context(out, ("Local reports since", since), ("Times", "mm:ss"), ("Percentiles", "PASS only"))
    if result["skipped"]:
        out.print(text(f"Unreadable reports skipped: {result['skipped']}", "warning"))
    if not result["hosts"]:
        out.print(text("No matching reports.", "muted"))
    for host in result["hosts"]:
        out.print(text(host["target"], "heading"))
        saturated = host["saturated_samples"] if host["samples"] else "—"
        totals = (duration(host["active_seconds"]), duration(host["concurrent_seconds"]),
                  host["peak_runs"], host["samples"], number(host["busy_percent"]), saturated,
                  gib(host["minimum_available_bytes"]), pressure(host["pressure"]))
        headers = ("Active", "Overlap", "Peak runs", "Samples", "Busy %", "≥90%", "Min GiB",
                   "PSI % CPU/Mem/IO")
        out.print(grid(headers, [totals], right=range(8), width=out.width))
        if host["damaged_samples"]:
            count = host["damaged_samples"]
            out.print(text(f"Unreadable host samples skipped: {count}", "warning"))
        keys = ("Project", "Scope", "Profile", "Jobs/par")
        rows, costs, loads = [], [], []
        for group in host["groups"]:
            states = f"{group['passed']}/{group['failed']}/{group['incomplete']}"
            scope = group["scope"]
            if scope == "selected":
                scope += "/" + ",".join(group["stages"])
            limits = f"{group['jobs']}/{group['parallel']}" if group["jobs"] else "-"
            label = group["project"], scope, group["profile"], limits
            last = ", ".join(f"{k} {v}" for k, v in group["last_stages"].items())
            cost = group["cpu_hours"]
            rows.append((*label, states, *(duration(group[k]) for k in ("p50", "p90", "p95")),
                         duration(group["after_failure_seconds"])))
            costs.append((*label, number(group["median_average_cpus"]),
                          gib(group["peak_memory_bytes"]),
                          f"{cost:.2f}" if cost is not None else "—",
                          f"{group['measured']}/{group['count']}", last or "—"))
            if any(row["load"] != "alone" for row in group["by_load"]):
                for row in group["by_load"]:
                    ratio = f"{row['ratio']:.2f}x" if row["ratio"] is not None else "-"
                    loads.append((*label, row["load"], row["count"], duration(row["p50"]),
                                  duration(row["p90"]), ratio))
        for headers, data in (
            (("Pass/fail/inc", "P50", "P90", "P95", "After fail"), rows),
            (("CPU", "Max GiB", "CPU-h", "Covered", "Last (PASS)"), costs),
            (("Other runs", "Pass", "P50", "P90", "Vs alone"), loads),
        ):
            if data:
                out.print()
                out.print(grid((*keys, *headers), data, right=range(4, 9), width=out.width))
        if hourly and host["hours"]:
            out.print()
            out.print(text("Host measurements during checks and scans", "heading"))
            headers = ("Hour", "Samples", "Busy %", "≥90%", "Min GiB", "PSI % CPU/Mem/IO")
            samples = [(row["hour"], row["samples"], number(row["busy_percent"]),
                        row["saturated_samples"], gib(row["minimum_available_bytes"]),
                        pressure(row["pressure"])) for row in host["hours"]]
            out.print(grid(headers, samples, right=range(1, 6), width=out.width))
        out.print()
