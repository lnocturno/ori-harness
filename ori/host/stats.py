"""Summarize observed runs, without treating overlapping worker times as additive."""

import json
import math
import re
import time
from collections import Counter, defaultdict
from functools import partial
from statistics import mean, median

from ori.check import telemetry
from ori.common.git import CheckError

from .history import folders, summary


def window(value):
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", value)
    if not match:
        raise CheckError("expected a time window such as 30m, 24h or 7d")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def timing(rows, key="seconds"):
    values = sorted(r[key] for r in rows)
    if not values:
        return dict(p50=None, p90=None, p95=None)
    return dict(p50=median(values), p90=values[math.ceil(0.90 * len(values)) - 1],
                p95=values[math.ceil(0.95 * len(values)) - 1])


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid measurement")
    return value


def optional(value):
    return None if value is None else number(value)


def run(record, path):
    start = number(record["worker_started_at"])
    length = number(record["worker_elapsed_seconds"])
    labels = [record[k] for k in ("project", "scope")]
    stages = record["stages"]
    plan = tuple(sorted(s["name"] for s in stages))
    if (not all(isinstance(s, str) and s for s in [*labels, *plan, record["target"]])
            or not plan or len(set(plan)) != len(plan)
            or record["state"] not in ("PASS", "FAIL", "INCOMPLETE")):
        raise ValueError("invalid run")
    limits = tuple(optional(record[k]) or 0
                   for k in ("cpu_percent", "memory_bytes", "cpu_weight"))
    guest = record["kunit"]
    size = (number(guest["cpus"]), number(guest["memory_gib"])) if guest else ()
    key = (*labels, *limits, size, plan)
    for stage in stages:
        if "run_seconds" in stage:
            number(stage["run_seconds"])
            if type(stage["jobs"]) is not int or stage["jobs"] < 1:
                raise ValueError("invalid jobs")
            for field in ("queue_seconds", "dependency_seconds", "cpu_seconds",
                          "peak_memory_bytes"):
                optional(stage.get(field))
    finishes = [(number(s["finished_after_seconds"]), s["name"]) for s in stages
                if "finished_after_seconds" in s]
    failures = [number(s["finished_after_seconds"]) for s in stages
                if s["state"] == "FAIL" and "finished_after_seconds" in s]
    worker = optional(record["worker_seconds"])
    tail = max(0, worker - min(failures)) if failures and worker is not None else None
    cpu = optional(record["cpu_seconds"])
    average = cpu / worker if cpu is not None and worker else None
    return dict(key=key, path=path, start=start, end=start + length, stages=stages,
                state=record["state"], seconds=number(record["seconds"]),
                average=average, peak=optional(record["peak_memory_bytes"]), cpu=cpu,
                last=max(finishes)[1] if finishes else None, tail=tail,
                osak=record["scope"] != "check", checks=0, scans=0)


def concurrency(runs):
    events = []
    for i, row in enumerate(runs):
        if row["end"] > row["start"]:
            events.extend(((row["start"], 1, i), (row["end"], -1, i)))
    active = {}
    busy = overlap = previous = peak = 0
    for now, delta, i in sorted(events):
        # Other projects affect contention but never extend the selected activity.
        if now > previous and any(r["selected"] for r in active.values()):
            busy += now - previous
            peak = max(peak, len(active))
            if len(active) > 1:
                overlap += now - previous
                scans = sum(r["osak"] for r in active.values())
                for row in active.values():
                    row["scans"] = max(row["scans"], scans - row["osak"])
                    checks = len(active) - scans - (not row["osak"])
                    row["checks"] = max(row["checks"], checks)
        if delta > 0:
            active[i] = runs[i]
        else:
            del active[i]
        previous = now
    return dict(active_seconds=round(busy, 2), concurrent_seconds=round(overlap, 2),
                peak_runs=peak)


def stage_stats(passed):
    """Compare equal pool sizes. Never treat missing counters as zero usage."""
    groups = defaultdict(list)
    for row in passed:
        for stage in row["stages"]:
            if "run_seconds" in stage:
                groups[stage["name"], stage["jobs"]].append(stage)
    results = []
    for (name, jobs), stages in sorted(groups.items()):
        cpus = [s["cpu_seconds"] / s["run_seconds"] for s in stages
                if s.get("cpu_seconds") is not None and s["run_seconds"]]
        peaks = [s["peak_memory_bytes"] for s in stages if s.get("peak_memory_bytes") is not None]
        queue = [s["queue_seconds"] for s in stages if s.get("queue_seconds") is not None]
        deps = [s["dependency_seconds"] for s in stages if s.get("dependency_seconds") is not None]
        results.append(dict(
            name=name, jobs=jobs, count=len(stages), **timing(stages, "run_seconds"),
            median_queue_seconds=median(queue) if queue else None,
            median_dependency_seconds=median(deps) if deps else None,
            median_average_cpus=median(cpus) if cpus else None, cpu_samples=len(cpus),
            peak_memory_bytes=max(peaks, default=None), memory_samples=len(peaks),
        ))
    return sorted(results, key=lambda s: -s["p50"])


def summarize(key, rows):
    project, scope, cpu_percent, memory_bytes, cpu_weight, guest, plan = key
    passed = [r for r in rows if r["state"] == "PASS"]
    states = Counter(r["state"] for r in rows)
    cpu = [r["cpu"] for r in rows if r["cpu"] is not None]
    averages = [r["average"] for r in passed if r["average"] is not None]
    peak = max((r["peak"] for r in rows if r["peak"] is not None), default=None)
    tails = [r["tail"] for r in rows if r["state"] == "FAIL" and r["tail"] is not None]
    last = Counter(r["last"] for r in passed if r["last"])
    by_load = defaultdict(list)
    for row in passed:
        if row["end"] <= row["start"]:
            continue
        if row["scans"]:
            label = f"+{row['scans']} osak"
        elif row["checks"]:
            label = f"+{row['checks']} check"
        else:
            label = "alone"
        by_load[label].append(row)
    baseline = timing(by_load.get("alone", []))["p50"]
    loads = []
    for label, group in sorted(by_load.items(), key=lambda item: (item[0] != "alone", item[0])):
        times = timing(group)
        ratio = round(times["p50"] / baseline, 2) if baseline else None
        loads.append(dict(load=label, count=len(group), ratio=ratio, **times))
    return dict(project=project, scope=scope, cpu_percent=cpu_percent,
                memory_bytes=memory_bytes, cpu_weight=cpu_weight,
                kunit=dict(cpus=guest[0], memory_gib=guest[1]) if guest else None,
                plan=plan, stages=stage_stats(passed),
                count=len(rows), passed=states["PASS"], failed=states["FAIL"],
                incomplete=states["INCOMPLETE"], measured=len(cpu),
                cpu_hours=sum(cpu) / 3600 if cpu else None, last_stages=dict(last.most_common()),
                median_average_cpus=median(averages) if averages else None, peak_memory_bytes=peak,
                after_failure_seconds=round(sum(tails), 2) if tails else None,
                **timing(passed), by_load=loads)


def host_sample(line):
    data = json.loads(line)
    host = data["host"]
    at = int(number(data["at"]))
    time.localtime(at)  # Reject timestamps outside the platform range.
    ratio = number(host["busy_cpus"]) / number(host["cpus"])
    if ratio > 1:
        raise ValueError("invalid CPU sample")
    pressure = {k: number(v) for k, v in host["pressure"].items()}
    return at, dict(busy=ratio, ram=optional(host.get("available_bytes")),
                    disk=optional(host.get("disk_free_bytes")), pressure=pressure)


def read_samples(rows):
    # Several workers can sample the same host in the same second. Count it once.
    samples = {}
    damaged = 0
    for row in rows:
        path = row["path"].parent / "_worker/usage.jsonl"
        try:
            with path.open("rb") as stream:
                for line in stream:
                    try:
                        stamp, sample = host_sample(line)
                    except (AttributeError, ArithmeticError, KeyError, OSError,
                            TypeError, ValueError):
                        damaged += 1
                        continue
                    # Count one CPU/PSI reading but keep the lowest observed free space.
                    current = samples.setdefault(stamp, sample)
                    for key in ("ram", "disk"):
                        value = sample[key]
                        if value is not None and (current[key] is None or value < current[key]):
                            current[key] = value
        except FileNotFoundError:
            continue
        except OSError:
            damaged += 1
    return samples, damaged


def load(samples):
    ratios = [s["busy"] for s in samples]
    memory = [s["ram"] for s in samples if s["ram"] is not None]
    disk = [s["disk"] for s in samples if s["disk"] is not None]
    pressure = defaultdict(list)
    for sample in samples:
        for name, value in sample["pressure"].items():
            pressure[name].append(value)
    busy = round(100 * mean(ratios), 2) if ratios else None
    return dict(samples=len(ratios), busy_percent=busy,
                saturated_samples=sum(r >= 0.9 for r in ratios),
                minimum_available_bytes=min(memory, default=None),
                minimum_disk_free_bytes=min(disk, default=None), disk_samples=len(disk),
                pressure={k: round(mean(v), 2) for k, v in pressure.items()})


def host_stats(target, rows):
    intervals = concurrency(rows)
    rows = [r for r in rows if r["selected"]]
    groups = defaultdict(list)
    for row in rows:
        groups[row["key"]].append(row)
    samples, damaged = read_samples(rows)
    hours = defaultdict(list)
    for stamp, value in samples.items():
        hours[time.strftime("%Y-%m-%d %H:00", time.localtime(stamp))].append(value)
    return dict(target=target, **intervals, **load(samples.values()), damaged_samples=damaged,
                hours=[dict(hour=k, **load(v)) for k, v in sorted(hours.items())],
                groups=[summarize(k, v) for k, v in sorted(groups.items())])


def stats(args):
    if args.runs and (args.hourly or args.stages):
        raise CheckError("--runs cannot be combined with --hourly or --stages")
    runs = []
    if not args.json:
        args.display = partial(args.display, hourly=args.hourly, stages=args.stages)
    now = time.time()
    since = now - window(args.since)
    hosts = defaultdict(list)
    selected = set()
    count = skipped = 0
    discovery_errors = []

    def unreadable(path, error):
        nonlocal skipped
        skipped += 1
        discovery_errors.append(f"{path}: {error}")

    for path in folders(on_error=unreadable):
        try:
            record = telemetry.read(path)
            started = number(record["started_at"])
            if started > now:
                continue
            if started < since and started + number(record["seconds"]) <= since:
                continue
            matches = started >= since and args.project in (None, record["project"])
            if args.runs:
                if matches:
                    item = summary(record, path)
                    if args.runs == "all" or item["state"] == "FAIL":
                        runs.append(item)
                continue
            row = run(record, path)
            target = record["target"]
            row["selected"] = matches
            if row["selected"]:
                selected.add(target)
                count += 1
            hosts[target].append(row)
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, OSError):
            skipped += 1
    if args.runs:
        runs.sort(key=lambda row: row["finished_at"], reverse=True)
        return dict(status="INCOMPLETE" if skipped else "PASS", since=since, until=now,
                    project=args.project, count=len(runs), skipped=skipped, runs=runs,
                    discovery_errors=discovery_errors)
    results = [host_stats(k, hosts[k]) for k in sorted(selected)]
    incomplete = skipped or any(r["damaged_samples"] for r in results)
    return dict(status="INCOMPLETE" if incomplete else "PASS", since=since, until=now,
                project=args.project, count=count, skipped=skipped, hosts=results,
                discovery_errors=discovery_errors)
