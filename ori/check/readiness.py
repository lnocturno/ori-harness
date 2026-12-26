"""One set of admission decisions for the controller and host diagnostics."""

from . import kunit
from .resources import build_memory_gib


def missing(caps, names):
    absent = sorted(name for name in names if not caps["tools"].get(name))
    return ["missing tools: " + ", ".join(absent)] if absent else []


def require_zstd(caps):
    if not caps["python_zstd"]:
        raise ValueError("requires Python 3.14+ with compression.zstd")


def runtime(caps, host):
    errors = missing(caps, ("rsync", "python3", "git"))
    if not caps["stage_runtime"]:
        errors.append("systemd cannot enforce CPU and memory limits")
    if not caps["workspace_writable"]:
        errors.append("/var/tmp is not writable")
    if host and host.ram_gib < build_memory_gib(1):
        errors.append("insufficient RAM budget for one job")
    return errors


def problems(plan, host, caps, tasks):
    """Return all blocking reasons grouped by the affected job."""
    groups = plan.host_issues(caps, tasks)
    common = runtime(caps, host)
    if common:
        groups.setdefault("runtime", []).extend(common)
    if kunit.JOB.name in tasks:
        guest = kunit.issues(host, caps)
        if guest:
            groups.setdefault("kunit", []).extend(guest)
    return groups
