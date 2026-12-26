"""Coverage declared by a project, independent of host and driver discovery."""

from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import cached_property


@dataclass(frozen=True)
class Coverage:
    """Project checks run as a unit. A named analyzer selection never certifies all scans."""

    components: tuple[str, ...]
    full_scope: str = "check"

    def required(self, scope):
        if scope != self.full_scope:
            raise ValueError(f"unsupported check scope: {scope}")
        return set(self.components)

    def expand(self, only):
        return set(only or self.components)

    def scope(self, only):
        return "selected" if only else self.full_scope


class Executor(StrEnum):
    LINT = "lint"
    CHECKPATCH = "checkpatch"
    SCAN = "scan"
    EXPORT = "export"
    COMMAND = "command"
    MODULE = "module"
    GUEST = "guest"


@dataclass(frozen=True)
class Stage:
    name: str
    executor: Executor = Executor.SCAN
    max_jobs: int | None = None
    phase: str | None = None


@dataclass(frozen=True)
class Job:
    name: str
    component: str
    stages: tuple[Stage, ...] = ()

    @property
    def steps(self):
        return self.stages or (Stage(self.name),)

    @property
    def outputs(self):
        return tuple(stage.name for stage in self.steps)


@dataclass(frozen=True)
class SharedBuild:
    """Only the build stage of the producer is evidence for its consumers."""

    producer: str
    stage: str
    consumers: frozenset[str]


@dataclass(frozen=True)
class RunPlan:
    """An ordered assignment, its expected results and the shared build dependency."""

    coverage: Coverage
    jobs: tuple[Job, ...]
    shared: SharedBuild | None = None

    @cached_property
    def steps(self):
        return {stage.name: stage for job in self.jobs for stage in job.steps}

    @property
    def guest(self):
        return any(stage.executor == Executor.GUEST for stage in self.steps.values())

    @property
    def scans(self):
        return frozenset(n for n, s in self.steps.items() if s.executor == Executor.SCAN)

    @cached_property
    def native(self):
        return frozenset(n for n, s in self.steps.items()
                         if s.executor in (Executor.SCAN, Executor.CHECKPATCH))

    @property
    def commands(self):
        return [n for n, s in self.steps.items() if s.executor == Executor.COMMAND]

    def describe(self):
        edges = self.dependencies
        return [dict(**asdict(step), job=job.name, component=step.phase or job.component,
                     after=edges.get(step.name), database=self.database_for(step.name))
                for job in self.jobs for step in job.steps]

    def __post_init__(self):
        if not self.jobs or len(self.tasks) != len(set(self.tasks)):
            raise ValueError("expected a nonempty plan with unique jobs")
        if len(self.stages) != len(set(self.stages)):
            raise ValueError("duplicate stage in check plan")
        if any(job.component not in self.coverage.components for job in self.jobs):
            raise ValueError("unknown job component")
        build = self.shared
        if build:
            producers = [job.name for job in self.jobs if build.stage in job.outputs]
            if (producers != [build.producer] or not build.consumers
                    or not build.consumers <= set(self.tasks) - {build.producer}):
                raise ValueError("invalid shared build dependency")

    @property
    def tasks(self):
        return [job.name for job in self.jobs]

    @property
    def stages(self):
        return [stage for job in self.jobs for stage in job.outputs]

    @property
    def dependencies(self):
        """Chain stages within a job. Readers only wait for the exported database."""
        edges = {stage: prev for job in self.jobs
                 for prev, stage in zip(job.outputs, job.outputs[1:])}
        if self.shared:
            edges.update({job.outputs[0]: self.shared.stage for job in self.jobs
                          if job.name in self.shared.consumers})
        return edges

    def matches(self, stages):
        """A missing or repeated result cannot satisfy the assignment."""
        expected = set(self.stages)
        return (isinstance(stages, list) and len(stages) == len(expected)
                and all(isinstance(row, dict) and isinstance(row.get("name"), str)
                        for row in stages)
                and {row["name"] for row in stages} == expected)

    def database_for(self, task):
        if self.shared and task in self.shared.consumers:
            return self.shared.stage
        return None

    def rows(self, stages, components):
        selected = [job for job in self.jobs if job.component in components]
        names = {step.name for job in self.jobs for step in job.steps
                 if (step.phase or job.component) in components}
        if self.shared and any(job.name in self.shared.consumers for job in selected):
            names.add(self.shared.stage)
        return [row for row in stages if row["name"] in names]
