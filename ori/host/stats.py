"""Summarize observed runs, without treating overlapping worker times as additive."""

import json
import math
import re
import time
from collections import Counter, defaultdict
from functools import partial
from statistics import mean, median

from ori.check.common import read_object
from ori.check.report import SCHEMA
from ori.common.git import CheckError

from .history import folders


def window(value):
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", value)
    if not match:
        raise CheckError("expected a time window such as 30m, 24h or 7d")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def timing(rows):
    values = sorted(r["seconds"] for r in rows)
    if not values:
        return dict(p50=None, p90=None, p95=None)
    return dict(p50=median(values), p90=values[math.ceil(0.90 * len(values)) - 1],
                p95=values[math.ceil(0.95 * len(values)) - 1])


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid measurement")
    return value


def run(report, path):
    stats = report["statistics"]
    worker = stats["worker"]
    phases = stats["phases_seconds"]
    # started_at_ns is recorded after setup. Locate the SSH worker phase on the
    # workstation clock, so different host clocks cannot introduce false overlaps.
    start = number(report["started_at_ns"]) / 1e9
    start += sum(number(phases.get(k, 0)) for k in ("plan", "host", "pack", "upload", "probe"))
    length = number(phases.get("worker", 0))
    labels = [report[k] for k in ("project", "scope")]
    plan = sorted(report["expected"])
    if (not all(isinstance(s, str) for s in [*labels, *plan, report["target"]])
            or report["state"] not in ("PASS", "FAIL", "INCOMPLETE")):
        raise ValueError("invalid report")
    limits = worker.get("budget", {})
    key = (*labels, number(limits.get("cpu_percent", 0)), number(limits.get("memory_bytes", 0)),
           number(limits.get("cpu_weight", 0)), tuple(plan))
    finishes = [(number(s["finished_after_seconds"]), s["name"]) for s in report["stages"]
                if "finished_after_seconds" in s and isinstance(s["name"], str)]
    failures = [number(s["finished_after_seconds"]) for s in report["stages"]
                if s["state"] == "FAIL" and "finished_after_seconds" in s]
    tail = None
    if failures and "seconds" in worker:
        tail = max(0, number(worker["seconds"]) - min(failures))
    average = stats.get("average_cpus")
    peak = worker.get("sampled_peak_memory_bytes")
    return dict(key=key, path=path, start=start, end=start + length,
                state=report["state"], seconds=number(report["seconds"]),
                average=number(average) if average is not None else None,
                peak=number(peak) if peak is not None else None,
                cpu=number(stats["cpu_seconds"]) if "cpu_seconds" in stats else None,
                last=max(finishes)[1] if finishes else None, tail=tail,
                osak=report["scope"] != "check", checks=0, scans=0)


def concurrency(runs):
    events = []
    for i, row in enumerate(runs):
        if row["end"] > row["start"]:
            events.extend(((row["start"], 1, i), (row["end"], -1, i)))
    active = {}
    busy = overlap = previous = peak = 0
    for now, delta, i in sorted(events):
        if active and now > previous:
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


def summarize(key, rows):
    project, scope, cpu_percent, memory_bytes, cpu_weight, stages = key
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
                stages=stages, count=len(rows), passed=states["PASS"], failed=states["FAIL"],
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
    available = host.get("available_bytes")
    if available is not None:
        number(available)
    return at, (ratio, available, pressure)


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
                    samples.setdefault(stamp, sample)
        except FileNotFoundError:
            continue
        except OSError:
            damaged += 1
    return samples, damaged


def load(samples):
    ratios = [r for r, _, _ in samples]
    memory = [m for _, m, _ in samples if m is not None]
    pressure = defaultdict(list)
    for _, _, values in samples:
        for name, value in values.items():
            pressure[name].append(value)
    busy = round(100 * mean(ratios), 2) if ratios else None
    return dict(samples=len(ratios), busy_percent=busy,
                saturated_samples=sum(r >= 0.9 for r in ratios),
                minimum_available_bytes=min(memory, default=None),
                pressure={k: round(mean(v), 2) for k, v in pressure.items()})


def host_stats(target, rows):
    intervals = concurrency(rows)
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
    if not args.json:
        args.display = partial(args.display, hourly=args.hourly)
    now = time.time()
    since = now - window(args.since)
    hosts = defaultdict(list)
    skipped = 0
    for path in folders():
        try:
            report = read_object(path)
            if report.get("schema") != SCHEMA or not report["target"]:
                continue
            if not since <= number(report["started_at_ns"]) / 1e9 <= now:
                continue
            row = run(report, path)
            hosts[report["target"]].append(row)
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, OSError):
            skipped += 1
    results = [host_stats(k, v) for k, v in sorted(hosts.items())]
    incomplete = skipped or any(r["damaged_samples"] for r in results)
    return dict(status="INCOMPLETE" if incomplete else "PASS", since=since, until=now,
                skipped=skipped, hosts=results)
