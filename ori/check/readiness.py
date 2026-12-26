"""One set of admission decisions for the controller and host diagnostics."""

from dataclasses import dataclass

from . import kunit
from .resources import build_memory_gib


@dataclass(frozen=True)
class Finding:
    stage: str
    requirement: str
    detail: str
    state: str = "BLOCKED"


def missing(caps, names, stage):
    for name in sorted(names):
        if not caps["tools"].get(name):
            yield Finding(stage, name, f"missing tools: {name}", "MISSING")


def require_zstd(caps):
    if not caps["python_zstd"]:
        raise ValueError("requires Python 3.14+ with compression.zstd")


def probe(caps, stage, check):
    try:
        check(caps)
    except ValueError as exc:
        requirement = "compression.zstd" if check is require_zstd else stage
        yield Finding(stage, requirement, str(exc))


def runtime(caps, host):
    yield from missing(caps, ("rsync", "python3", "git"), "runtime")
    if not caps["stage_runtime"]:
        yield Finding("runtime", "systemd", "systemd cannot enforce CPU and memory limits")
    if not caps["workspace_writable"]:
        yield Finding("runtime", "/var/tmp", "/var/tmp is not writable")
    if host and host.ram_gib < build_memory_gib(1):
        yield Finding("runtime", "ram_gib", "insufficient RAM budget for one job")


def guest(caps, host):
    for item in caps["guest_missing"]:
        yield Finding("kunit", item, f"unavailable: {item}", "MISSING")
    if caps.get("kunit_debugfs") is False:
        yield Finding("kunit", "debugfs", "KUnit debugfs disabled")
    if not host.guest_cpus or not host.guest_mib:
        yield Finding("kunit", "guest", "KUnit requires guest_cpus and guest_mib")
        return
    if host.cpus < host.guest_cpus:
        yield Finding("kunit", "cpus", f"needs {host.guest_cpus} vCPUs, budget {host.cpus}")
    minimum = kunit.guest_memory_gib(host.guest_mib)
    if host.ram_gib < minimum:
        yield Finding("kunit", "ram_gib",
                      f"needs {minimum} GiB including QEMU, budget {host.ram_gib} GiB")


class Admission:
    """Evaluate the plan alone, or include the resolved host's execution limits."""

    def findings(self, caps, tasks, *, host=None):
        yield from self.requirements(caps, tasks)
        if host is not None and kunit.JOB.name in tasks:
            yield from guest(caps, host)

    def host_issues(self, caps, tasks, *, host=None):
        """Group rejection messages by job for runner logs."""
        issues = {}
        common = runtime(caps, host) if host is not None else ()
        for item in (*common, *self.findings(caps, tasks, host=host)):
            issues.setdefault(item.stage, []).append(item.detail)
        return issues
