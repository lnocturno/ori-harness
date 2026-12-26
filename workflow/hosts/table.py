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
