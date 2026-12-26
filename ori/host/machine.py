"""Read host facts over SSH without entering a container or creating a systemd unit."""

import os
import platform
import shutil
from pathlib import Path


def machine():
    kernel = platform.release()
    memory = Path("/proc/meminfo").read_text().splitlines()
    kib = {line.split(":")[0]: int(line.split()[1]) for line in memory
           if line.startswith(("MemTotal:", "MemAvailable:"))}
    controllers = Path("/sys/fs/cgroup/cgroup.controllers")
    cpuinfo = Path("/proc/cpuinfo").read_text(errors="replace").splitlines()
    model = next((line.partition(":")[2].strip() for line in cpuinfo
                  if line.startswith(("model name", "Hardware"))), None)
    try:
        system = platform.freedesktop_os_release().get("PRETTY_NAME")
    except (OSError, AttributeError):
        system = None
    headers = [Path("/lib/modules") / kernel / "build", Path("/usr/src/kernels") / kernel]
    return dict(
        cpus=len(os.sched_getaffinity(0)), online_cpus=os.cpu_count(),
        ram_gib=kib["MemTotal"] // 1048576, memory_bytes=kib["MemTotal"] * 1024,
        available_bytes=kib["MemAvailable"] * 1024 if "MemAvailable" in kib else None,
        kernel=kernel, system=system, arch=platform.machine(), model=model,
        python=platform.python_version(), kvm=os.access("/dev/kvm", os.R_OK | os.W_OK),
        cgroup_v2=controllers.is_file(), headers=any((p / "Makefile").is_file() for p in headers),
        tools={name: bool(shutil.which(name)) for name in
               ("rsync", "podman", "systemd-run", "qemu-system-x86_64", "virtme-run")},
    )
