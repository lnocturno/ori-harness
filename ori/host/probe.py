"""Read existing private worker directories over SSH without preparing a workspace."""

import fcntl
import json
import os
import select
import shutil
import stat
import time
from pathlib import Path


def private(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def active_runs(parent):
    runs = []
    missing = 0
    try:
        if not private(parent):
            return [], 1
        for run in parent.glob("ori-check.*"):
            try:
                if not private(run):
                    continue
                with (run / "active.lock").open() as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass  # The worker holds its exclusive lock throughout execution.
                    else:
                        continue
                    try:
                        row = json.loads((run / "live.json").read_bytes())
                        if row["id"] != run.name or abs(time.time() - row["sampled_at"]) > 5:
                            missing += 1
                            continue
                        if not {"stages", "finished", "project", "kind", "snapshot", "total",
                                "seconds", "ref", "cpus", "memory_bytes"} <= row.keys():
                            missing += 1
                            continue
                        runs.append(row)
                    except (OSError, KeyError, TypeError, ValueError):
                        missing += 1
            except FileNotFoundError:
                continue  # Transfer, or cleanup between directory listing and open.
    except FileNotFoundError:
        pass
    return runs, missing


def snapshot(host):
    workspace = Path("/var/tmp")
    runs, missing = active_runs(workspace / f"ori-check-runs-{os.getuid()}")
    sample = dict(**host.sample(), runs=runs, missing=missing)
    try:
        disk = shutil.disk_usage(workspace)
    except OSError as exc:
        sample.update(disk_free_bytes=None, disk_total_bytes=None, disk_error=str(exc))
    else:
        sample.update(disk_free_bytes=disk.free, disk_total_bytes=disk.total)
    return sample


def serve(host, watch):
    host.sample()
    time.sleep(0.5)
    while True:
        print(json.dumps(snapshot(host)), flush=True)
        if not watch or select.select([0], [], [], 2)[0]:
            return
