"""Plan OSA-K scans independently of a project's build and regression commands."""

import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from integrations.osa_k import discovery
from ori.check import readiness
from ori.check.plan import Coverage, Executor, Job, RunPlan, SharedBuild, Stage
from ori.check.resources import StagePool
from projects.manifest import RESERVED_CHECKS


def scan_pools(run, cpus):
    """Split the logical CPU budget among parallel scans with the same prerequisite."""
    after = run.dependencies
    peers = Counter(after.get(n) for n, step in run.steps.items() if step.max_jobs != 1)
    pools = {}
    for name, step in run.steps.items():
        jobs = 1
        if step.max_jobs != 1:
            width = math.ceil(cpus / peers[after.get(name)])
            jobs = min(width, step.max_jobs or width)
        # Keep serial analyzers running alongside wide pools.
        pools[name] = StagePool(jobs, max(1, 10000 // jobs))
    return pools


@dataclass(frozen=True)
class ScanPolicy:
    """Project requirements beyond the OSA-K CLI contract."""

    enabled: bool = True
    variants: tuple[tuple[str, str], ...] = ()
    export_tools: tuple[str, ...] = ()
    environment: Callable[[str], dict] | None = None
    check_export: Callable[[dict], None] | None = None
    check_metadata: Callable[[str, dict, dict, bool], None] | None = None


class OsaKPlan(readiness.Admission):
    """Resolve enabled native scans and one optional compiler database."""

    host_tools = ("make", "gcc")
    coverage = Coverage(("analyzers",), full_scope="osak")

    @classmethod
    def coverage_for(cls, policy, commands):
        return cls.coverage

    def needs_scans(self, selected):
        return True

    needs_drivers = needs_scans

    def __init__(self, project, data, checks):
        self.export_tools = checks.scans.export_tools
        self.specs = discovery.capabilities(data, project) if data is not None else {}
        self.scans = set(self.specs)
        if conflicts := sorted(self.scans & RESERVED_CHECKS):
            raise ValueError(f"OSA-K analyzer names conflict with local checks: {conflicts}")
        self.resolved = data.get("plan") if data else None
        self.db_users = set(self.resolved["consumers"]) if self.resolved else set()

    def selected_scans(self, chosen):
        scans = self.scans if "analyzers" in chosen else self.scans & chosen
        if "analyzers" in chosen and not scans:
            raise ValueError("no enabled analyzers")
        for tool in scans:
            if "full" not in self.specs[tool]["selectors"]:
                raise ValueError(f"{tool} does not support full analysis")
        return scans

    def validate_selection(self, selected, *, pending=False):
        if "analyzers" in (selected or ()):
            raise ValueError("omit --only to run all enabled OSA-K analyzers")
        unknown = set(selected or ()) - self.scans
        if pending:
            unknown &= RESERVED_CHECKS
        if unknown:
            raise ValueError(f"unknown checks {sorted(unknown)}")

    def resolve(self, selected):
        self.validate_selection(selected)
        scans = self.selected_scans(self.coverage.expand(selected))
        if not self.resolved or not scans <= self.resolved["checks"].keys():
            raise ValueError("missing OSA-K plan for selected analyzers")
        tasks = sorted(scans)
        if self.db_users.intersection(tasks):
            tasks.insert(0, "analyzer-build")
        return self.describe(tasks)

    def describe(self, tasks):
        consumers = self.db_users.intersection(tasks)
        shared = (SharedBuild("analyzer-build", "analyzer-build", frozenset(consumers))
                  if consumers else None)
        jobs = []
        for name in tasks:
            if name == "analyzer-build":
                step = Stage(name, Executor.EXPORT)
            else:
                step = Stage(name, Executor.SCAN, self.resolved["checks"][name]["max_jobs"])
            jobs.append(Job(name, "analyzers", (step,)))
        return RunPlan(self.coverage, tuple(jobs), shared)

    def requirements(self, caps, tasks):
        yield from prerequisites(caps, self.export_tools if self.db_users.intersection(tasks)
                                 else None)
        # ProjectOps can select a build tree unrelated to the running kernel.
        for name in sorted(self.scans.intersection(tasks)):
            yield from analyzer(caps, name)
            if self.resolved["checks"][name]["family"] == "kbuild":
                yield from readiness.missing(caps, ("make",), name)


def prerequisites(caps, export_tools):
    yield from readiness.probe(caps, "runtime", readiness.require_zstd)
    if export_tools is not None:
        yield from readiness.missing(caps, export_tools, "analyzer-build")
        if not caps["private_mounts"]:
            yield readiness.Finding("analyzer-build", "private_mounts",
                                    "private mount namespace unavailable")


def analyzer(caps, name):
    tool = caps["analyzers"][name]
    if tool["state"] != "READY":
        yield readiness.Finding(name, name, tool["error"], tool["state"])
