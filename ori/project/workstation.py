"""Probe shared installation requirements once per invocation."""

import re
import shutil
import subprocess
from collections import Counter
from functools import cached_property
from pathlib import Path

from ori.agents import codex
from ori.check.hosts import config_path, load_config
from ori.check.readiness import Finding

from . import registry, skills
from .installation import ROOT, role_copy


def revision(directory, ref="HEAD"):
    if not (directory / ".git").exists():
        return None
    result = subprocess.run(["git", "--no-lazy-fetch", "-C", directory, "rev-parse",
                             "--verify", ref], text=True, capture_output=True)
    return result.stdout.strip() if not result.returncode else None


def components():
    values = {"ori-harness": dict(head=revision(ROOT), path=str(ROOT))}
    for name in ("osa-k", "review-prompts"):
        directory = ROOT / "vendor" / name
        head = revision(directory)
        pin = revision(ROOT, "HEAD:vendor/" + name)
        state = "missing" if not head else "pinned" if pin == head else "mismatch"
        values[name] = dict(head=head, pin=pin, state=state, path=str(directory))
    return values


def skill_problems(items):
    for item in items:
        if item["state"] != "installed":
            name = item["name"]
            stage = skills.WORKFLOWS.get(name, "skills")
            yield Finding(stage, name, f"{item['link']} is {item['state']}. Run setup from {ROOT}")


class Workstation:
    def __init__(self, bindir):
        self.bindir = bindir
        self.tools = {}
        self.shared = {}
        self.skills = {"ori-harness": list(skills.inspect())}

    def requirements(self, project):
        checks = self.installation.copy()
        if "check" in project.capabilities:
            checks["hosts"] = self.hosts
        if "review" in project.capabilities:
            checks["reviewer"] = self.review
        self.shared.update(checks)
        return [issue for group in checks.values() for issue in group]

    def project_skills(self, project):
        if project.prerequisites.skills:
            items = list(skills.inspect(project))
            self.skills[project.name] = items
            yield from skill_problems(items)

    @cached_property
    def checkout(self):
        return components()

    def details(self):
        checkout = self.checkout
        if (command := self.tool("ori")) and Path(command).resolve() == ROOT / "bin/ori":
            self.tools["ori"]["version"] = checkout["ori-harness"]["head"]
        for name in ("gh", "glab"):
            if not (path := self.tool(name)):
                continue
            try:
                result = subprocess.run([path, "--version"], text=True, capture_output=True,
                                        timeout=5)
            except (OSError, subprocess.SubprocessError):
                continue
            match = re.search(r"\b\d+\.\d+(?:\.\d+)*", result.stdout)
            if not result.returncode and match:
                self.tools[name]["version"] = match[0]
        paths = dict(harness=str(ROOT), commands=str(self.bindir),
                     skills=str(Path.home() / ".agents/skills"), config=str(registry.settings()[0]),
                     registry=str(registry.state_file()))
        counts = {name: Counter(item["state"] for item in items)
                  for name, items in self.skills.items()}
        return dict(components=checkout, tools=self.tools, paths=paths, skills=counts)

    def tool(self, name):
        if name not in self.tools:
            self.tools[name] = dict(path=shutil.which(name))
        return self.tools[name]["path"]

    @cached_property
    def installation(self):
        issues = []
        checks = {"command": issues}
        checks["skills"] = list(skill_problems(self.skills["ori-harness"]))
        dependencies = checks["dependencies"] = []
        for name, item in self.checkout.items():
            if item.get("pin") and item["state"] != "pinned":
                dependencies.append(Finding(
                    "dependencies", name, f"vendor/{name} is {item['state']}. "
                    f"Run git submodule update --init vendor/{name} in {ROOT}",
                ))
        target = self.bindir / "ori"
        if not target.is_symlink() or target.resolve() != ROOT / "bin/ori":
            issues.append(Finding("local", "ori", f"{target}: run setup from {ROOT}"))
        command = self.tool("ori")
        if not command or Path(command).resolve() != ROOT / "bin/ori":
            issues.append(Finding("local", "ori", f"ori resolves to {command or 'nothing'}; "
                                  f"put {self.bindir} first on PATH"))
        issues = checks["runtime"] = []
        probes = {
            "git": (["--no-lazy-fetch", "--version"],
                    "git must support --no-lazy-fetch (Git 2.45+ or an equivalent backport)"),
            "python3": (["-I", "-B", "-c", "import sys; print(sys.version.split()[0]); "
                         "sys.exit(sys.version_info < (3, 11))"],
                        "python3 on PATH must be version 3.11 or later"),
        }
        for name, (args, reason) in probes.items():
            path = self.tool(name)
            if not path:
                issues.append(Finding("local", name, f"{name}: missing from PATH"))
                continue
            try:
                result = subprocess.run([path, *args], text=True, capture_output=True)
            except OSError as exc:
                issues.append(Finding("local", name, str(exc), "UNKNOWN"))
                continue
            self.tools[name]["version"] = result.stdout.strip().removeprefix("git version ")
            if result.returncode:
                issues.append(Finding("local", name, reason))
        return checks

    @cached_property
    def review(self):
        issues = []
        for source, target in codex.personal_roles(ROOT):
            if not source.is_file():
                issues.append(Finding("review", source.name,
                                      f"missing installation source: {source}"))
            elif (target.is_symlink() or not target.is_file()
                  or target.read_bytes() != role_copy(source.read_bytes())):
                issues.append(Finding("review", source.name, f"{target}: run setup from {ROOT} "
                                      "to install the current role file"))
        return issues

    @cached_property
    def hosts(self):
        issues = []
        try:
            load_config(config_path())
        except (OSError, ValueError, KeyError) as exc:
            issues.append(Finding("check", "host configuration", str(exc)))
        return issues
