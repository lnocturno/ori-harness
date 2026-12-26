"""One mandatory worker assignment per project."""

from . import kunit
from .plan import Coverage, Executor, Job, RunPlan, Stage


class CheckPlanner:
    host_tools = ()
    shared_budget = True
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
        self.required_tools = checks.required_tools
        self.coverage = checks.coverage

    def needs_scans(self, selected):
        return False

    needs_drivers = needs_scans

    def validate_selection(self, selected, *, pending=False):
        if selected is not None:
            raise ValueError("ori check requires the entire project plan")

    def resolve(self, selected):
        self.validate_selection(selected)
        jobs = [Job("lint", "lint", (Stage("lint", Executor.LINT),))]
        if self.build_job:
            jobs.append(self.build_job)
        for name, cmd in self.commands.items():
            step = Stage(name, Executor.COMMAND, cmd.max_jobs)
            jobs.append(Job(name, cmd.component, (step,)))
        return RunPlan(self.coverage, tuple(jobs))

    def width(self, jobs, parallel, cpus):
        return min(len(jobs), parallel)

    def host_supports(self, caps, tasks):
        return all(caps["tools"].get(tool) for tool in self.required_tools)


class KernelCheckPlanner(CheckPlanner):
    host_tools = kunit.TOOLS
    build_job = kunit.JOB
    built_in = False

    def host_supports(self, caps, tasks):
        return (super().host_supports(caps, tasks) and caps["kernel_devel"]
                and (self.built_in or caps.get("kunit_module")))
