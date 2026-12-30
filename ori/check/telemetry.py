"""One independent, versioned observation per fresh check or OSA-K scan."""

from .common import dump, read_object, say
from .report import stage_verdict

VERSION = 1
FILENAME = "telemetry.json"
STAGE_FIELDS = (
    "name", "state", "jobs", "started_after_seconds", "finished_after_seconds",
    "dependency_seconds", "queue_seconds", "run_seconds", "cpu_seconds", "peak_memory_bytes",
)


def save(folder, report, guest):
    stats = report["statistics"]
    worker = stats["worker"]
    phases = stats["phases_seconds"]
    # The controller clock is common to all targets. Setup precedes started_at_ns.
    start = report["started_at_ns"] / 1e9
    offset = sum(phases.get(k, 0) for k in ("plan", "host", "pack", "upload", "probe"))
    budget = worker.get("budget", {})
    record = dict(
        version=VERSION, project=report["project"], snapshot=report["snapshot"],
        host=report["host"], target=report["target"], scope=report["scope"],
        state=report["state"], started_at=start, seconds=report["seconds"],
        worker_started_at=start + offset, worker_elapsed_seconds=phases.get("worker", 0),
        worker_seconds=worker.get("seconds"), phases_seconds=phases,
        cpu_seconds=stats.get("cpu_seconds"),
        peak_memory_bytes=worker.get("sampled_peak_memory_bytes"),
        cpu_percent=budget.get("cpu_percent"), memory_bytes=budget.get("memory_bytes"),
        cpu_weight=budget.get("cpu_weight"), kunit=guest,
        stages=[dict({k: row[k] for k in STAGE_FIELDS if k in row}, verdict=stage_verdict(row))
                for row in report["stages"]],
    )
    try:
        dump(folder / FILENAME, record)
    except OSError as error:
        say(f"Could not save host telemetry in {folder} ({error})")


def read(path):
    record = read_object(path)
    if type(record.get("version")) is not int or record["version"] != VERSION:
        raise ValueError("unsupported telemetry version")
    return record
