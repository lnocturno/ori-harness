"""Resolve one policy for the workstation and isolated worker."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from importlib.resources import files

import projects
from ori.osak.inventory import CHECKPATCH_RUNTIME, HOST_EXECUTABLES
from ori.osak.plan import ScanPolicy

from .checks import CheckPlanner
from .commands import Command, CommandHooks
from .kunit import KUnit


@dataclass(frozen=True)
class ProjectChecks:
    """A project's check policy. Keep scans and project checks independent."""

    scans: ScanPolicy = ScanPolicy()
    planner: type = CheckPlanner
    gitlinks: dict[str, str] = field(default_factory=dict)
    packages: dict[str, tuple[str, ...]] = field(default_factory=dict)
    fingerprint_env: tuple[str, ...] = ()
    kernel_tree_env: tuple[str, str] | None = None
    environment: Callable[[str], dict] | None = None
    hooks: dict[str, CommandHooks] = field(default_factory=dict)
    commands: dict[str, Command] = field(default_factory=dict)
    kunit: KUnit | None = None
    lint_tools: tuple[str, ...] = ()
    patches: dict[str, tuple[str, str]] = field(default_factory=dict)

    def configured(self, project, settings, lint):
        scans = replace(self.scans, enabled=False)
        specs = settings.get("commands", {})
        if unknown := self.hooks.keys() - specs.keys():
            raise ValueError(f"hooks for unknown project commands: {sorted(unknown)}")
        for name, hooks in self.hooks.items():
            if missing := set(hooks.packages) - self.packages.keys():
                raise ValueError(f"{name}: undefined packages {sorted(missing)}")
        commands = {name: Command(**spec, hooks=self.hooks.get(name, CommandHooks()))
                    for name, spec in sorted(specs.items())}
        patches = {}
        for name, directory in settings.get("checkpatch", {}).items():
            stage = "checkpatch" if name == project else f"checkpatch-{name}"
            if stage in commands:
                raise ValueError(f"{stage}: conflicts with a Checkpatch stage")
            patches[stage] = (name, directory)
        return replace(self, scans=scans, commands=commands, patches=patches,
                       lint_tools=lint.required_tools if lint else ())

    @property
    def checkout_probes(self):
        return [*self.patches, *(n for n, cmd in self.commands.items() if cmd.hooks.checkout_probe)]

    @property
    def coverage(self):
        return self.planner.coverage_for(self.scans, self.commands)

    @property
    def worker_env(self):
        keys = self.fingerprint_env
        if self.scans.enabled:
            keys += ("KERNEL_BUILD", "TARGET_KERNEL_RELEASE", "SMATCH_DATA_DIR")
        return keys

    @property
    def required_tools(self):
        names = {"git", "python3", *self.planner.host_tools, *self.lint_tools}
        if self.patches:
            names.update(CHECKPATCH_RUNTIME)
        for command in self.commands.values():
            names.update(command.required_tools)
        return names

    @property
    def worker_tools(self):
        """Use one worker identity across full runs and component reruns."""
        names = self.required_tools
        if self.scans.enabled:
            names.update(HOST_EXECUTABLES)
        if self.kunit:
            names.update(("virtme-run", "qemu-system-x86_64", "modinfo", "modprobe",
                          "insmod", "rmmod"))
        return sorted(names)

    def plan(self, project, data=None):
        return self.planner(project, data, self)


def bound_project(root, head):
    return projects.select(root, capability="check", revision=head)


def assignment_key(project):
    return f"osak:{project.name}" if project.osak_only else project.name


def assigned_project(name):
    """Read the embedded assignment without consulting worker paths or Git config."""
    if not isinstance(name, str):
        raise ValueError("invalid project binding")
    key = name.removeprefix("osak:")
    path = files("projects") / "selected" / "project.toml"
    project = projects.Project.load(path)
    if project.name != key or "check" not in project.capabilities:
        raise ValueError(f"unknown check project {name!r}")
    return project.for_osak() if name.startswith("osak:") else project
