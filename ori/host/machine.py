"""Small capacity query for host config, plus the doctor's shared probes."""

import os
import platform
import shutil
from pathlib import Path


def machine():
    memory = Path("/proc/meminfo").read_text().splitlines()
    kib = {line.split(":")[0]: int(line.split()[1]) for line in memory
           if line.startswith("MemTotal:")}
    return dict(cpus=len(os.sched_getaffinity(0)), ram_gib=kib["MemTotal"] // 1048576,
                memory_bytes=kib["MemTotal"] * 1024, kernel=platform.release())


def workspace():
    path = "/var/tmp"
    usage = shutil.disk_usage(path)
    # A bind mount can have a different type from its parent.
    resolved = Path(path).resolve()
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    mount = max((row for row in map(str.split, mounts) if resolved.is_relative_to(row[4])),
                key=lambda row: len(row[4]))
    return dict(path=path, filesystem=mount[mount.index("-") + 1], mount=mount[4],
                free_bytes=usage.free, total_bytes=usage.total)


def inspect(request):
    from ori.check.capabilities import capabilities, managed_path
    from ori.osak.inventory import inventory

    env = dict(os.environ, PATH=managed_path(), LC_ALL="C")
    caps = capabilities(env, tools=request["tools"], packages=request["packages"],
                        guest=request["guest"], shared=request["shared"])
    if request["scans"]:
        caps["analyzers"] = inventory(env, request["scans"])
    try:
        system = platform.freedesktop_os_release().get("PRETTY_NAME")
    except (OSError, AttributeError):
        system = None
    cpuinfo = Path("/proc/cpuinfo").read_text(errors="replace").splitlines()
    model = next((line.partition(":")[2].strip() for line in cpuinfo
                  if line.startswith(("model name", "Hardware"))), None)
    caps.update(machine(), system=system, model=model, workspace=workspace())
    return caps
