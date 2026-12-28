import contextlib
import os
import re
import shlex
import subprocess as sp
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .common import HERE, dump, read_object

SLICE = Path("/sys/fs/cgroup/oricheck.slice")


def memory_kib(field):
    return int(re.search(rf"^{field}:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)[1])


@dataclass(frozen=True)
class Budget:
    """Effective limits for all stages of one run."""
    cpu_percent: int
    memory_bytes: int
    cpu_weight: int = 100

    @property
    def cpus(self):
        return self.cpu_percent / 100

    @property
    def ram_gib(self):
        return self.memory_bytes / (1 << 30)


@dataclass(frozen=True)
class StagePool:
    jobs: int
    cpu_weight: int


def physical_cores():
    """Count each core once, including when only one of its siblings is allowed."""
    siblings = set()
    for cpu in os.sched_getaffinity(0):
        path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/core_cpus_list")
        try:
            group = path.read_text().strip()
        except OSError:
            group = ""
        # A guest may expose no topology. Count each such CPU independently.
        siblings.add(group or str(cpu))
    return len(siblings)


def slice_name(run):
    # A dash has a structural meaning in a systemd slice name.
    return f"oricheck-{run.name.split('.')[-1].encode().hex()}.slice"


def stage_scope(log):
    parent = slice_name(log.parents[2])
    return f"{parent}/{parent.removesuffix('.slice')}-{log.parent.name}.scope"


@contextlib.contextmanager
def run_slice(name, budget):
    """Apply the run's aggregate limits before starting any stage."""
    # StartTransientUnit sets limits before the first scope starts and leaves
    # no persistent drop-ins for completed runs.
    properties = ["CPUWeight", "t", str(budget.cpu_weight),
                  "MemoryMax", "t", str(budget.memory_bytes)]
    if budget.cpu_percent < len(os.sched_getaffinity(0)) * 100:
        properties.extend(["CPUQuotaPerSecUSec", "t", str(budget.cpu_percent * 10_000)])
    sp.run([
        "busctl", "--quiet", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
        name, "fail", str(len(properties) // 3), *properties, "0",
    ], check=True, timeout=10)
    try:
        yield
    finally:
        sp.run(["systemctl", "stop", name], check=True, timeout=20)


def scope_command(parent, memory, *, weight=100):
    cmd = ["systemd-run", "--quiet", "--collect", "--scope", f"--slice={parent}",
           "-p", f"CPUWeight={weight}"]
    if memory is not None:
        cmd.extend(["-p", f"MemoryMax={memory}G"])
    return cmd


def cpu_seconds(scope):
    with contextlib.suppress(OSError, KeyError, ValueError, OverflowError):
        cpu = dict(line.split() for line in (scope / "cpu.stat").read_text().splitlines())
        return int(cpu["usage_usec"]) / 1_000_000


def current_memory(scope):
    with contextlib.suppress(OSError, ValueError):
        return int((scope / "memory.current").read_text())


def scope_usage(scope):
    """Read each optional cgroup v2 counter independently."""
    usage = {}
    if (seconds := cpu_seconds(scope)) is not None:
        usage["cpu_seconds"] = seconds
    with contextlib.suppress(OSError, ValueError):
        usage["peak_memory_bytes"] = int((scope / "memory.peak").read_text())
    return usage


def usage_file(log):
    return log.parents[2] / "tmp" / f"{log.parent.name}.usage.json"


def accounted(log, cmd):
    """Keep the scope alive until the child exits and its counters are saved."""
    status = sp.run(cmd).returncode
    with contextlib.suppress(OSError):
        dump(usage_file(log), scope_usage(SLICE / stage_scope(log)))
    return status if status >= 0 else 128 - status


def stage_usage(log):
    # A timeout can stop the whole scope before the counters are collected.
    with contextlib.suppress(OSError, ValueError):
        data = read_object(usage_file(log))
        return {key: data[key] for key in ("cpu_seconds", "peak_memory_bytes")
                if type(data.get(key)) in (int, float) and data[key] >= 0}
    return {}


def execute(cmd, cwd, env, log, timeout, stop, memory, weight):
    with log.open("w") as stream:
        parent, unit = stage_scope(log).split("/")
        cmd = [
            *scope_command(parent, memory, weight=weight),
            "--unit", unit,
            "-p", f"RuntimeMaxSec={timeout}s",
            "-p", "TimeoutStopSec=8s",
            sys.executable, str(HERE), "_account", str(log), *map(str, cmd),
        ]
        print("$ " + shlex.join(cmd), file=stream, flush=True)
        proc = sp.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=stream,
            stderr=sp.STDOUT,
            start_new_session=True,
            stdin=sp.DEVNULL,
        )
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline and not stop.is_set():
                try:
                    return proc.wait(timeout=0.75)
                except sp.TimeoutExpired:
                    pass
            raise RuntimeError("cancelled" if stop.is_set() else f"timeout after {timeout}s")
        finally:
            if (
                proc.poll() is None
                or sp.run(
                    ["systemctl", "is-active", "--quiet", unit],
                    stdout=sp.DEVNULL,
                    stderr=sp.DEVNULL,
                ).returncode
                == 0
            ):
                # Analyzer wrappers and virtiofsd can start new process groups.
                sp.run(["systemctl", "stop", unit], stdout=stream, stderr=stream, timeout=20)
                try:
                    proc.wait(timeout=5)
                except sp.TimeoutExpired:
                    proc.kill()
                    proc.wait()
