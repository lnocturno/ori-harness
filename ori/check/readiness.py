"""One set of admission decisions for the controller and host diagnostics."""

from dataclasses import dataclass

from . import kunit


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


def runtime(caps, budget):
    yield from missing(caps, ("rsync", "python3", "git"), "runtime")
    if not caps["stage_runtime"]:
        yield Finding("runtime", "systemd", "systemd cannot enforce CPU and memory limits")
    if not caps["workspace_writable"]:
        yield Finding("runtime", "/var/tmp", "/var/tmp is not writable")
    if budget and budget.cpu_percent < 1:
        yield Finding("runtime", "cpus", "CPU budget below 1%")
    if budget and budget.ram_gib < 2:
        yield Finding("runtime", "ram_gib", "insufficient RAM budget for one job")


def guest(caps, budget, size):
    for item in caps["guest_missing"]:
        yield Finding("kunit", item, f"unavailable: {item}", "MISSING")
    if caps.get("kunit_debugfs") is False:
        yield Finding("kunit", "debugfs", "KUnit debugfs disabled")
    cpus = size["cpus"]
    if budget.cpus < cpus:
        yield Finding("kunit", "cpus", f"needs {cpus} vCPUs, budget {budget.cpus:g}")
    minimum = kunit.guest_memory_gib(size)
    if budget.ram_gib < minimum:
        yield Finding("kunit", "ram_gib",
                      f"needs {minimum} GiB including QEMU, budget {budget.ram_gib:g} GiB")


class Admission:
    """Evaluate the plan alone, or include the resolved host's execution limits."""

    def findings(self, caps, tasks, *, budget=None, size=None):
        yield from self.requirements(caps, tasks)
        if budget is not None and kunit.JOB.name in tasks:
            yield from guest(caps, budget, size)

    def host_issues(self, caps, tasks, *, budget=None, size=None):
        """Group rejection messages by job for runner logs."""
        issues = {}
        common = runtime(caps, budget) if budget is not None else ()
        for item in (*common, *self.findings(caps, tasks, budget=budget, size=size)):
            issues.setdefault(item.stage, []).append(item.detail)
        return issues
