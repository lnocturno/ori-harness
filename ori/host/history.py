"""Discover completed local telemetry for both the monitor and offline statistics."""

import stat
from functools import lru_cache
from heapq import nlargest

from ori.check import telemetry
from ori.check.history import report_root, report_runs
from ori.storage import paths


def folders(*, on_error=lambda path, error: None):
    """Keep live hosts visible and let offline reports count discovery errors."""
    try:
        projects = list(paths.projects(on_error=on_error))
    except OSError as error:
        on_error(paths.state() / "projects", error)
        return
    for directory in projects:
        for osak in (False, True):
            root = report_root(directory.name, osak)
            for run in report_runs(root, on_error=on_error):
                path = run / telemetry.FILENAME
                try:
                    if stat.S_ISREG(path.lstat().st_mode):
                        yield path
                except FileNotFoundError:
                    continue
                except OSError as error:
                    on_error(path, error)


def summary(data, path):
    row = {k: data[k] for k in ("project", "scope", "snapshot", "target", "state")}
    seconds = data["seconds"]
    end = data["started_at"] + seconds
    failed = [s["name"] for s in data["stages"] if s["state"] == "FAIL"]
    if (not all(isinstance(s, str) and s for s in (*row.values(), *failed))
            or row["state"] not in ("PASS", "FAIL", "INCOMPLETE")
            or not 0 <= seconds <= end < 253402300800):
        raise ValueError("invalid run metadata")
    return dict(**row, seconds=seconds, finished_at=end, failed_stages=failed,
                report=str(path.parent.absolute()))


@lru_cache(maxsize=2048)
def completed(path, modified_ns):
    """Reuse only compact metadata between frames, invalidated on report changes."""
    return summary(telemetry.read(path), path)


def recent(targets, limit=3):
    rows = []
    for path in folders():
        try:
            row = completed(path, path.stat().st_mtime_ns)
        except (KeyError, OSError, TypeError, ValueError, OverflowError):
            continue
        if row["target"] in targets:
            rows.append(row)
    return nlargest(limit, rows, key=lambda row: row["finished_at"])
