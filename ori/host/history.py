"""Read completed controller reports only. A workspace or progress file is not a result."""

import math
import time
from functools import lru_cache

from ori.check.common import read_object
from ori.check.history import report_root
from ori.check.report import SCHEMA


def folders():
    for osak in (False, True):
        # Exclude per-host copies of summary.json inside each report.
        yield from report_root(osak).glob("*/*/????????-??????-*/summary.json")


@lru_cache(maxsize=2048)
def completed(path, modified_ns):
    """Reuse only compact metadata between frames, invalidated on report changes."""
    data = read_object(path)
    if data["schema"] != SCHEMA:
        return None
    row = {k: data[k] for k in ("project", "scope", "snapshot", "target", "state")}
    seconds = float(data["seconds"])
    if not all(isinstance(s, str) for s in row.values()) or not math.isfinite(seconds):
        return None
    return dict(**row, seconds=seconds, finished_at=modified_ns / 1e9)


def recent(targets, limit=3):
    reports = []
    for path in folders():
        try:
            reports.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    rows = []
    for modified, path in sorted(reports, reverse=True):
        try:
            row = completed(path, modified)
        except (KeyError, OSError, TypeError, ValueError, OverflowError):
            continue
        if row and row["target"] in targets:
            rows.append(row)
            if len(rows) == limit:
                break
    return rows


def capacities(targets):
    """Last observed host capacity at check time, never an availability signal."""
    known = {}
    for path in folders():
        try:
            report = read_object(path)
            target = report["target"]
            if report["schema"] != SCHEMA or target not in targets:
                continue
            stamp = report["started_at_ns"] / 1e9
            if not math.isfinite(stamp) or stamp <= known.get(target, {}).get("at", 0):
                continue
            time.localtime(stamp)  # Reject out-of-range timestamps before rendering.
            observed = read_object(path.parent / "hosts.json")["available"][target]
            cpus, ram = observed["cpus"], observed["ram_gib"]
            if type(cpus) is int and cpus > 0 and type(ram) is int and ram > 0:
                known[target] = dict(cpus=cpus, ram_gib=ram, at=stamp)
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            continue
    return known


def last_passes(targets, scope):
    """Report a historical success separately from current host eligibility."""
    latest = {}
    for path in folders():
        try:
            row = completed(path, path.stat().st_mtime_ns)
        except (KeyError, OSError, TypeError, ValueError, OverflowError):
            continue
        if (row and row["target"] in targets and row["scope"] == scope
                and row["state"] == "PASS"):
            projects = latest.setdefault(row["target"], {})
            if row["finished_at"] > projects.get(row["project"], {}).get("finished_at", 0):
                projects[row["project"]] = row
    return latest
