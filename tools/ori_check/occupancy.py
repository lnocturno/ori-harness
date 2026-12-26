"""Linux host counters shared by the worker and the standalone SSH reader."""

import contextlib
from pathlib import Path


class HostUsage:
    def __init__(self, proc=Path("/proc")):
        self.proc = proc
        self.previous = None

    def sample(self):
        # guest and guest_nice are already included in user and nice.
        lines = (self.proc / "stat").read_text().splitlines()
        user, nice, system, idle, wait, irq, softirq, steal = map(int, lines[0].split()[1:9])
        count = sum(line.startswith("cpu") for line in lines) - 1
        busy = user + nice + system + irq + softirq
        total = busy + idle + wait + steal
        previous = self.previous
        self.previous = total, busy, count
        cpus = None
        if previous and count == previous[2] and total > previous[0]:
            delta = (busy - previous[1]) / (total - previous[0])
            if 0 <= delta <= 1:
                cpus = round(count * delta, 2)
        memory = {key: int(rest.split()[0]) * 1024
                  for line in (self.proc / "meminfo").read_text().splitlines()
                  for key, _, rest in [line.partition(":")]
                  if key in ("MemTotal", "MemAvailable")}
        pressure = {}
        for name in ("cpu", "memory", "io"):
            with contextlib.suppress(OSError, ValueError, IndexError, KeyError):
                some = (self.proc / "pressure" / name).read_text().splitlines()[0]
                fields = dict(pair.split("=") for pair in some.split()[1:])
                pressure[name] = float(fields["avg10"])
        return dict(cpus=count, busy_cpus=cpus, memory_bytes=memory["MemTotal"],
                    available_bytes=memory.get("MemAvailable"), pressure=pressure)
