"""Shared project capabilities and declarative setup requirements."""

import re
import subprocess
from dataclasses import dataclass

from .patch_lint import check_executables, relative

CAPABILITIES = {"check", "dev", "series", "lint", "publish", "review", "merge"}
RESERVED_CHECKS = {"check", "lint", "test", "build", "selected", "analyzers", "analyzer-build",
                   "kunit", "kunit-build", "kunit-run", "hosts", "repair-packs", "worker"}


@dataclass(frozen=True)
class Prerequisites:
    tools: tuple[str, ...] = ()
    executables: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()

    @classmethod
    def parse(cls, table):
        allowed = {"tools", "executables", "skills"}
        if not isinstance(table, dict) or table.keys() - allowed:
            raise ValueError("expected [setup] with tools or executables")
        skills = table.get("skills", [])
        if not isinstance(skills, list) or not all(
            isinstance(s, str) and re.fullmatch("ori-[a-z0-9-]+", s) for s in skills
        ):
            raise ValueError("expected skill names in setup.skills")
        if len(set(skills)) != len(skills):
            raise ValueError("duplicate setup skill")
        tools = table.get("tools", [])
        executables = table.get("executables", [])
        if not isinstance(tools, list) or not all(relative(t) and "/" not in t for t in tools):
            raise ValueError("expected command names in setup.tools")
        if not isinstance(executables, list) or not all(map(relative, executables)):
            raise ValueError("expected repository-relative paths in setup.executables")
        return cls(tuple(tools), tuple(executables), tuple(skills))

    def check(self, root, problems):
        check_executables(root, self.executables, problems)


def check_commands(commands):
    if not isinstance(commands, dict) or not commands:
        raise ValueError("expected named tables in check.commands")
    for name, spec in commands.items():
        if not re.fullmatch("[a-z][a-z0-9_-]*", name) or name in RESERVED_CHECKS:
            raise ValueError(f"invalid or reserved check name: {name}")
        keys = {"argv", "description", "tools", "component", "env", "max_jobs"}
        if not isinstance(spec, dict) or spec.keys() - keys:
            raise ValueError(f"{name}: invalid check command options")
        if "description" in spec:
            label = spec["description"]
            if not isinstance(label, str) or not label.strip() or not label.isprintable():
                raise ValueError(f"{name}: expected a single-line command description")
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not all(
            isinstance(arg, str) and arg.strip() and "\0" not in arg for arg in argv
        ):
            raise ValueError(f"{name}: expected an argument list")
        tools = spec.get("tools", [])
        if not isinstance(tools, list) or not all(relative(t) and "/" not in t for t in tools):
            raise ValueError(f"{name}: expected command names in tools")
        component = spec.get("component", "test")
        if component not in {"build", "test"}:
            raise ValueError(f"{name}: unsupported check component")
        jobs = spec.get("max_jobs", 1)
        if type(jobs) is not int or jobs < 1:
            raise ValueError(f"{name}: expected a positive max_jobs")
        env = spec.get("env", {})
        if not isinstance(env, dict) or not all(
            re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", k)
            and k not in {"OSA_K", "BUILD_JOBS", "PYTHON_CPU_COUNT", "j", "PATH"}
            and isinstance(v, str) and "\0" not in v for k, v in env.items()
        ):
            raise ValueError(f"{name}: invalid command environment")


def check_settings(table):
    """Validate declarative commands before applying any extension hooks."""
    if not isinstance(table, dict) or table.keys() - {"config_dir", "commands", "checkpatch"}:
        raise ValueError("invalid [check] options")
    check_commands(table.get("commands"))
    if "checkpatch" in table:
        profiles = table["checkpatch"]
        if ("config_dir" in table or not isinstance(profiles, dict) or not profiles
                or not all(re.fullmatch("[a-z][a-z0-9-]*", name) and relative(directory)
                           for name, directory in profiles.items())):
            raise ValueError("use [check.checkpatch] with project names and relative directories")
    if "config_dir" in table and not relative(table["config_dir"]):
        raise ValueError("check.config_dir must be a repository-relative directory")
    return table


def validate(project):
    if not re.fullmatch(r"[a-z][a-z0-9-]*", project.name):
        raise ValueError(f"invalid project name: {project.name!r}")
    if project.check and "checkpatch" in project.check:
        if project.name not in project.check["checkpatch"]:
            raise ValueError(f"missing check.checkpatch.{project.name}")
    if project.report_language not in ("ru", "en"):
        raise ValueError("expected project.report_language ru or en")
    # Packaged workers read trusted bundled branch names without a Git checkout.
    branch = project.base_branch
    if branch.startswith("-") or (project.directory and subprocess.run(
        ["git", "check-ref-format", "refs/heads/" + branch]
    ).returncode):
        raise ValueError(f"invalid project base branch: {branch!r}")
    capabilities = set(project.capabilities)
    if unknown := capabilities - CAPABILITIES:
        raise ValueError(f"unsupported project capabilities: {sorted(unknown)}")
    if capabilities & {"merge", "publish"} and not {"check", "lint", "series"} <= capabilities:
        raise ValueError("publication and integration require series, lint and check")
    if "merge" in capabilities and not {"dev", "series"} <= capabilities:
        raise ValueError("merge requires dev and series")
    if "publish" in capabilities:
        if project.forge not in ("gitlab", "github"):
            raise ValueError("unsupported publication forge")
    if "review" in capabilities:
        if project.forge not in ("gitlab", "github"):
            raise ValueError("unsupported review forge")
        if project.review_language not in ("ru", "en"):
            raise ValueError("expected review language ru or en")
    repository = project.github_repository
    if project.forge == "github" and capabilities & {"publish", "review"}:
        if not isinstance(repository, str) or not re.fullmatch(
            r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository
        ) or repository.split("/")[1] in (".", ".."):
            raise ValueError("expected project.github_repository in owner/name form")
    elif repository is not None:
        raise ValueError("github_repository requires GitHub review or publication")
