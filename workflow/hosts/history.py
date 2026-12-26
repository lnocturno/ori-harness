"""Read completed controller reports only. A workspace or progress file is not a result."""

import math
from functools import lru_cache

from ori_check.common import read_object
from ori_check.history import report_root
from ori_check.report import SCHEMA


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
