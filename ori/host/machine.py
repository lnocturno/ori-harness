"""Small capacity query for host config, plus the doctor's shared probes."""

import os
import platform
from pathlib import Path


def machine():
    memory = Path("/proc/meminfo").read_text().splitlines()
    kib = {line.split(":")[0]: int(line.split()[1]) for line in memory
           if line.startswith("MemTotal:")}
    return dict(cpus=len(os.sched_getaffinity(0)), ram_gib=kib["MemTotal"] // 1048576,
                memory_bytes=kib["MemTotal"] * 1024, kernel=platform.release())


def inspect(request):
    from ori.check.capabilities import capabilities, managed_path
    from ori.osak.inventory import inventory

    env = dict(os.environ, PATH=managed_path(), LC_ALL="C")
    caps = capabilities(env, tools=request["tools"], packages=request["packages"],
                        guest=request["guest"], shared=request["shared"])
    if request["scans"]:
        caps["analyzers"] = inventory(env, request["scans"])
    return caps
