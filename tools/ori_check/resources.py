import contextlib
import fcntl
import os
import re
import shlex
import subprocess as sp
import sys
import time
from collections import Counter
from pathlib import Path

from .common import HERE, dump, read_object

SLICE = Path("/sys/fs/cgroup/oricheck.slice")


def memory_kib(field):
    return int(re.search(rf"^{field}:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)[1])


def build_memory_gib(jobs):
    return 1 + (jobs + 1) // 2


def slice_name(run):
    # A dash has a structural meaning in a systemd slice name.
    return f"oricheck-{run.name.split('.')[-1].encode().hex()}.slice"


def stage_scope(log):
    parent = slice_name(log.parents[2])
    return f"{parent}/{parent.removesuffix('.slice')}-{log.parent.name}.scope"


@contextlib.contextmanager
def run_slice(name, cpus, *, memory_gib=None):
    """Give each run an equal share under contention and a single aggregate ceiling."""
    # StartTransientUnit sets limits before the first scope starts and leaves
    # no persistent drop-ins for completed runs.
    properties = ["CPUWeight", "t", "100"]
    if memory_gib is None or cpus < len(os.sched_getaffinity(0)):
        properties.extend(["CPUQuotaPerSecUSec", "t", str(cpus * 1_000_000)])
    if memory_gib is not None:
        properties.extend(["MemoryMax", "t", str(memory_gib << 30)])
    sp.run([
        "busctl", "--quiet", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
        name, "fail", str(len(properties) // 3), *properties, "0",
    ], check=True, timeout=10)
    try:
        yield
    finally:
        sp.run(["systemctl", "stop", name], check=True, timeout=20)


def scope_command(parent, memory, *, jobs=1):
    # Under load, keep single-threaded analyzers running alongside wide pools.
    # CPUWeight is relative within this run and never caps idle CPU use.
    weight = max(1, 10000 // jobs) if memory is None else 100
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


def unspent_kib(locks):
    """Count active reservations, including slots outside a smaller profile's budget."""
    leased = Counter()
    for path in locks.glob("gib-*"):
        with path.open() as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                leased[stream.read().strip()] += 1
    pending = 0
    for unit, gib in leased.items():
        # MemAvailable already excludes resident anonymous pages. Reclaimable
        # file cache cannot be credited against the scope's future demand.
        used = 0
        if re.fullmatch(r"oricheck-\w+\.slice/[-\w.]+\.scope", unit):
            stats = SLICE / unit / "memory.stat"
            try:
                fields = dict(line.split() for line in stats.read_text().splitlines())
                used = int(fields["anon"]) // 1024
            except (OSError, KeyError, ValueError):
                pass  # The scope may still be starting or outside this cgroup namespace.
        pending += max(0, (gib << 20) - used)
    return pending


@contextlib.contextmanager
def reserve_memory(memory, stop, timeout, memory_limit, reserve_gib=0.5, *, unit=""):
    """Reserve RAM across concurrent workers before starting a scope."""
    locks = Path("/run/lock") / f"ori-check-{os.getuid()}"
    locks.mkdir(mode=0o700, exist_ok=True)
    if memory > memory_limit:
        raise ValueError(f"stage requests {memory} GiB, target budget is {memory_limit} GiB")
    deadline = time.monotonic() + timeout
    while not stop.is_set():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"waited {timeout}s for {memory} GiB")
        with contextlib.ExitStack() as leases:
            remaining = memory
            with (locks / "allocation").open("a") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                # Account for pending demand and publish reservations atomically.
                available = memory_kib("MemAvailable") - unspent_kib(locks)
                if available >= (memory + reserve_gib) * 1048576:
                    for i in range(memory_limit):
                        stream = leases.enter_context((locks / f"gib-{i}").open("a"))
                        try:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            stream.close()
                            continue
                        stream.truncate(0)
                        stream.write(unit)
                        stream.flush()
                        remaining -= 1
                        if not remaining:
                            break
            if not remaining:
                yield
                return
        stop.wait(1)
    raise InterruptedError("run cancelled")


def execute(cmd, cwd, env, log, timeout, stop, memory):
    with log.open("w") as stream:
        parent, unit = stage_scope(log).split("/")
        cmd = [
            *scope_command(parent, memory, jobs=int(env["BUILD_JOBS"])),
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
