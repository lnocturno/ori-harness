"""Publish a disposable run snapshot and optional time series for local statistics."""

import contextlib
import json
import threading
import time

from . import resources
from .common import dump
from .occupancy import HostUsage


class Activity:
    def __init__(self, run, cfg, start):
        self.run = run
        self.start = start
        self.host = HostUsage()
        self.identity = dict(
            id=run.name, project=cfg["project"], snapshot=cfg["snapshot"], ref=cfg.get("ref"),
            kind="osak" if cfg["binding"].startswith("osak:") else "check",
            profile=cfg.get("profile"), jobs=cfg["options"]["jobs"], total=len(cfg["plan"]),
        )
        self.lock = threading.Lock()
        self.running = {}
        self.finished = {}
        self.previous = {}
        self.peak = 0

    def begin(self, name, jobs, started):
        with self.lock:
            self.running[name] = (jobs, started)

    def finish(self, row):
        with self.lock:
            name = row["name"]
            self.running.pop(name, None)
            self.finished[name] = row["state"]

    def usage(self, scope, now, start):
        cpu = resources.cpu_seconds(scope)
        elapsed = max(0, now - start)
        previous, stamp = self.previous.get(scope, (0, start))
        self.previous[scope] = cpu, now
        current = mean = None
        if cpu is not None and elapsed:
            mean = round(cpu / elapsed, 2)
            if previous is not None and now > stamp and cpu >= previous:
                current = round((cpu - previous) / (now - stamp), 2)
        return dict(seconds=round(elapsed, 2), cpus=current, average_cpus=mean,
                    memory_bytes=resources.current_memory(scope))

    def sample(self):
        with self.lock:
            running = self.running.copy()
            finished = self.finished.copy()
        now = time.monotonic()
        stamp = time.time()
        stages = []
        for name, (jobs, start) in running.items():
            log = self.run / "reports" / name / "console.log"
            scope = resources.SLICE / resources.stage_scope(log)
            stages.append(dict(name=name, jobs=jobs, **self.usage(scope, now, start)))
        self.peak = max(self.peak, sum(s["memory_bytes"] or 0 for s in stages))
        parent = resources.SLICE / resources.slice_name(self.run)
        usage = self.usage(parent, now, self.start)
        with contextlib.suppress(OSError):
            dump(self.run / "live.json", dict(**self.identity, **usage, sampled_at=stamp,
                                              stages=stages, finished=finished))
        # The final report transfer already collects files outside the stage directories.
        host = self.host.sample()
        if host["busy_cpus"] is not None:
            sample = dict(at=int(stamp), host=host, cpus=usage["cpus"],
                          memory_bytes=usage["memory_bytes"])
            with (self.run / "reports" / "usage.jsonl").open("a") as stream:
                print(json.dumps(sample, separators=(",", ":")), file=stream)
