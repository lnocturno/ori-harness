"""Small plain-text tables for terminals, watch mode and pipes."""

import time


def duration(seconds):
    if seconds is None:
        return "-"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


def number(value):
    return "-" if value is None else f"{value:.1f}"


def gib(value):
    return number(value / 2**30 if value is not None else None)


def pressure(values):
    return "/".join(number(values.get(key)) for key in ("cpu", "memory", "io"))


def table(rows):
    if len(rows) == 1:
        return
    cells = [[str(value) for value in row] for row in rows]
    widths = [max(map(len, column)) for column in zip(*cells)]
    for row in cells:
        line = "  ".join(value.ljust(width) for value, width in zip(row, widths))
        print("".join(c if c.isprintable() else " " for c in line.rstrip()))


def cpu_meter(host):
    total = host["cpus"]
    busy = host["busy_cpus"]
    if busy is None:
        return f"-/{total}"
    filled = round(10 * busy / total)
    return f"{'█' * filled}{'░' * (10 - filled)} {busy:.1f}/{total}"


def display_status(frame):
    print(time.strftime("Hosts   %Y-%m-%d %H:%M:%S", time.localtime(frame["at"])))
    hosts = [("HOST", "BUSY CPU", "ORI CPU", "AVAIL/TOTAL GiB", "PSI % CPU/MEM/IO", "CHECK/OSAK")]
    runs = [("HOST", "PROJECT", "KIND", "SNAPSHOT", "ELAPSED", "CPU", "GiB", "DONE", "ACTIVE")]
    stages = [("PROJECT", "RUN", "STAGE", "JOBS", "CPU NOW", "AVG", "GiB", "ELAPSED")]
    for host in frame["hosts"]:
        name = host["name"]
        if "error" in host:
            hosts.append((name, host["error"], "-", "-", "-", "-"))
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
    table(hosts)
    for rows in runs, stages:
        if len(rows) > 1:
            print()
            table(rows)
    if frame["recent"]:
        print("\nRecent local reports")
        rows = [("FINISHED", "TARGET", "PROJECT", "KIND", "SNAPSHOT", "RESULT", "ELAPSED")]
        for row in frame["recent"]:
            end = time.strftime("%m-%d %H:%M:%S", time.localtime(row["finished_at"]))
            rows.append((end, row["target"], row["project"], row["scope"], row["snapshot"][:8],
                         row["state"], duration(row["seconds"])))
        table(rows)


def display_stats(result, hourly):
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(result["since"]))
    print(f"Local reports since {since}   Times in mm:ss   Percentiles for PASS only")
    if result["skipped"]:
        print(f"Unreadable reports skipped: {result['skipped']}")
    if not result["hosts"]:
        print("No matching reports.")
    for host in result["hosts"]:
        print()
        saturated = host["saturated_samples"] if host["samples"] else "-"
        table([("TARGET", "ACTIVE", "OVERLAP", "PEAK RUNS", "SAMPLES", "BUSY %", ">=90%",
                "MIN AVAIL GiB", "PSI % CPU/MEM/IO"),
               (host["target"], duration(host["active_seconds"]),
                duration(host["concurrent_seconds"]), host["peak_runs"], host["samples"],
                number(host["busy_percent"]), saturated,
                gib(host["minimum_available_bytes"]), pressure(host["pressure"]))])
        if host["damaged_samples"]:
            print(f"Unreadable host samples skipped: {host['damaged_samples']}")
        rows = [("PROJECT", "SCOPE", "PROFILE", "JOBS/PAR", "PASS/FAIL/INC", "P50", "P90", "P95",
                 "CPU", "MAX GiB", "CPU-h", "COVERED", "AFTER FAIL", "LAST (PASS)")]
        loads = [("PROJECT", "SCOPE", "PROFILE", "JOBS/PAR", "OTHER RUNS", "PASS", "P50", "P90",
                  "VS ALONE")]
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
                         number(group["median_average_cpus"]), gib(group["peak_memory_bytes"]),
                         f"{cost:.2f}" if cost is not None else "-",
                         f"{group['measured']}/{group['count']}",
                         duration(group["after_failure_seconds"]), last or "-"))
            if any(row["load"] != "alone" for row in group["by_load"]):
                for row in group["by_load"]:
                    ratio = f"{row['ratio']:.2f}x" if row["ratio"] is not None else "-"
                    loads.append((*label, row["load"], row["count"], duration(row["p50"]),
                                  duration(row["p90"]), ratio))
        print()
        table(rows)
        if len(loads) > 1:
            print("\nOverlapping worker phases in local reports")
            table(loads)
        if hourly and host["hours"]:
            print("\nHost measurements during checks and scans")
            table([("HOUR", "SAMPLES", "BUSY %", ">=90%", "MIN AVAIL GiB", "PSI % CPU/MEM/IO"),
                   *((row["hour"], row["samples"], number(row["busy_percent"]),
                      row["saturated_samples"], gib(row["minimum_available_bytes"]),
                      pressure(row["pressure"])) for row in host["hours"])])
