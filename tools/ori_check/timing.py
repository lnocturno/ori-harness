"""Observations for one fresh check. None of these fields determine coverage."""

import os
import stat
import time


class Timeline:
    """Partition controller wall time, accumulating retries under the same phase."""

    def __init__(self):
        self.start = self.last = time.monotonic()
        self.phase = "setup"
        self.elapsed = {}

    def switch(self, phase):
        now = time.monotonic()
        self.elapsed[self.phase] = self.elapsed.get(self.phase, 0) + (now - self.last)
        self.last = now
        self.phase = phase

    def finish(self):
        self.switch(None)
        return round(self.last - self.start, 3), {
            key: round(value, 3) for key, value in self.elapsed.items()
        }


def collected_bytes(out, stages):
    """Logical size of the stage directories, excluding links and controller metadata."""
    total = 0

    def raise_error(error):
        raise error

    try:
        for name in stages:
            root = out / name
            if root.is_symlink() or not root.is_dir():
                continue
            for directory, _, files in os.walk(root, onerror=raise_error):
                for filename in files:
                    info = os.lstat(os.path.join(directory, filename))
                    if stat.S_ISREG(info.st_mode):
                        total += info.st_size
    except OSError:
        return None
    return total


def statistics(worker, stages):
    """Only give an aggregate when all executed stages supplied CPU counters."""
    result = dict(worker=worker)
    executed = [row for row in stages if "run_seconds" in row]
    measured = [row["cpu_seconds"] for row in executed if "cpu_seconds" in row]
    result.update(measured_stages=len(measured), executed_stages=len(executed))
    if measured and len(measured) == len(executed) and worker.get("seconds"):
        total = sum(measured)
        average = total / worker["seconds"]
        result.update(cpu_seconds=round(total, 3), average_cpus=round(average, 2))
        if worker.get("jobs"):
            result["cpu_budget_percent"] = round(100 * average / worker["jobs"], 1)
    return result


def timeline(row, duration, width=32):
    """Render concurrent stages against a single worker clock."""
    start = row["started_after_seconds"]
    end = start + row["run_seconds"]
    wait = start - row["memory_wait_seconds"]
    ready = wait - row["queue_seconds"]

    def column(value):
        return min(width, max(0, round(value / duration * width)))

    bar = [" "] * width
    for left, right, mark in ((ready, wait, "."), (wait, start, "~"), (start, end, "#")):
        for i in range(column(left), column(right)):
            bar[i] = mark
    bar[min(column(start), width - 1)] = "#"
    return "".join(bar)


def timing_lines(report):
    stats = report.get("statistics")
    if not stats:
        return
    worker = stats["worker"]
    yield ""
    yield f"Wall time {report['seconds']:.1f}s (overlapping stages are not added)"
    phases = list(stats["phases_seconds"].items())
    for i in range(0, len(phases), 5):
        yield "  " + " | ".join(f"{k} {v:.2f}s" for k, v in phases[i:i+5])
    if worker:
        details = []
        if "seconds" in worker:
            details.append(f"worker {worker['seconds']:.1f}s")
        if "cpu_budget_percent" in stats:
            details.append(f"{stats['cpu_seconds']:.1f} CPU-s")
            details.append(f"mean {stats['average_cpus']:.2f}/{worker['jobs']} CPUs "
                           f"({stats['cpu_budget_percent']:.1f}%)")
        else:
            details.append(f"CPU counters {stats['measured_stages']}/{stats['executed_stages']}")
        if peak := worker.get("sampled_peak_memory_bytes"):
            details.append(f"sampled peak {peak / 2**30:.2f} GiB")
        yield "  " + " | ".join(details)
    if stats.get("stage_bytes") is not None:
        yield f"  Stage files {stats['stage_bytes'] / 2**20:.1f} MiB"

    runs = [r for r in report["stages"] if "run_seconds" in r]
    if not runs:
        return
    # After a disconnect, only live completions may be available.
    duration = max(worker.get("seconds", 0), 0.001,
                   max(r["started_after_seconds"] + r["run_seconds"] for r in runs))
    yield ""
    yield "Seconds from worker start. Dep = prerequisite, Queue = scheduler, RAM = memory wait."
    yield "Timeline: . queued, ~ waiting for RAM, # running. Peak in MiB, Avg in CPUs."
    yield (f"{'Stage':20}  Start    Dep  Queue    RAM    Run Jobs   CPU-s   Avg   Peak"
           "  | Worker timeline                |")
    for row in sorted(runs, key=lambda r: r["started_after_seconds"]):
        seconds = row["run_seconds"]
        cpu = row.get("cpu_seconds")
        measured = f"{cpu:.1f}" if cpu is not None else "-"
        avg = f"{cpu / seconds:.2f}" if cpu is not None and seconds else "-"
        peak = row.get("peak_memory_bytes")
        mib = f"{peak / 2**20:.0f}" if peak is not None else "-"
        yield (f"{row['name']:20} {row['started_after_seconds']:6.1f} "
               f"{row['dependency_seconds']:6.1f} {row['queue_seconds']:6.1f} "
               f"{row['memory_wait_seconds']:6.1f} {seconds:6.1f} {row['jobs']:4} "
               f"{measured:>7} {avg:>5} {mib:>6}  |{timeline(row, duration)}|")
