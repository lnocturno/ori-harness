"""One mandatory worker assignment per project."""

import math

from ori.osak.inventory import CHECKPATCH_RUNTIME

from . import kunit, readiness
from .plan import Coverage, Executor, Job, RunPlan, Stage
from .resources import StagePool


def check_pools(run, cpus, cores, guest_cpus):
    """Short-lived siblings must not shrink a build for its entire lifetime."""
    width = min(cores, math.ceil(cpus))
    pools = {}
    for name, step in run.steps.items():
        if step.executor == Executor.GUEST:
            if type(guest_cpus) is not int or not 1 <= guest_cpus <= cpus:
                raise ValueError(
                    f"{name} requested {guest_cpus} CPUs with a run budget of {cpus:g}"
                )
            pools[name] = StagePool(guest_cpus, 100)
        elif step.executor == Executor.CHECKPATCH:
            pools[name] = StagePool(1, 10000)
        else:
            # Keep the CPU share independent of the number of compiler processes.
            pools[name] = StagePool(min(width, step.max_jobs or width), 1000)
    return pools


class CheckPlanner(readiness.Admission):
    host_tools = ()
    build_job = None

    @classmethod
    def coverage_for(cls, policy, commands):
        parts = {"lint", *(cmd.component for cmd in commands.values())}
        if cls.build_job:
            parts.update(("build", "test"))
        return Coverage(tuple(name for name in ("lint", "build", "test") if name in parts))

    def __init__(self, project, data, checks):
        if data is not None:
            raise ValueError("unexpected analysis data in project checks")
        self.commands = checks.commands
        self.checks = checks
        self.coverage = checks.coverage

    def needs_scans(self, selected):
        return False

    def needs_drivers(self, selected):
        return bool(self.checks.patches)

    def validate_selection(self, selected, *, pending=False):
        if selected is not None:
            raise ValueError("ori check requires the entire project plan")

    def resolve(self, selected):
        self.validate_selection(selected)
        jobs = [Job("lint", "lint", (Stage("lint", Executor.LINT),))]
        for name in self.checks.patches:
            jobs.append(Job(name, "lint", (Stage(name, Executor.CHECKPATCH, max_jobs=1),)))
        if self.build_job:
            jobs.append(self.build_job)
        for name, cmd in self.commands.items():
            step = Stage(name, Executor.COMMAND, cmd.max_jobs)
            jobs.append(Job(name, cmd.component, (step,)))
        return RunPlan(self.coverage, tuple(jobs))

    def requirements(self, caps, tasks):
        packages = set(self.checks.packages)
        for task in tasks:
            tools = set()
            probe = None
            if task == "lint":
                tools.update(self.checks.lint_tools)
            elif task in self.checks.patches:
                tools.update(CHECKPATCH_RUNTIME)
                probe = readiness.require_zstd
            elif task == "kunit":
                tools.update(self.host_tools)
                probe = self.checks.kunit.probe
            else:
                command = self.commands[task]
                tools.update(command.required_tools)
                tools.update(command.hooks.packages)
                packages.difference_update(command.hooks.packages)
                probe = command.hooks.probe
            yield from readiness.missing(caps, tools, task)
            if probe:
                yield from readiness.probe(caps, task, probe)
        yield from readiness.missing(caps, packages, "runtime")


class KernelCheckPlanner(CheckPlanner):
    host_tools = kunit.TOOLS
    build_job = kunit.JOB
    built_in = False

    def requirements(self, caps, tasks):
        yield from super().requirements(caps, tasks)
        if "kunit" in tasks:
            if not caps["kernel_devel"]:
                yield readiness.Finding("kunit", "kernel-devel", "missing matching kernel-devel",
                                        "MISSING")
            elif not self.built_in and not caps.get("kunit_module"):
                yield readiness.Finding("kunit", "kunit", "missing loadable KUnit module or tools")
