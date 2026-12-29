"""Probe shared installation requirements once per invocation."""

import shutil
import subprocess
from functools import cached_property
from pathlib import Path

from ori.agents import codex
from ori.check.hosts import config_path, load_config
from ori.check.readiness import Finding

from .installation import ROOT, personal_links, role_copy, source_available

LINK_CAPABILITIES = {
    "ori-series-finish": "check", "ori-series-osak": "check",
    "ori-dev": "dev",
    "ori-series": "series",
    "ori-mr-autofix": "publish",
    "ori-mr-dispatcher": "review",
    "ori-mr-publish": "publish",
    "ori-mr-review": "review",
}


def revisions():
    values = {}
    for key, ref in (("harness", "HEAD"), ("osa_k", "HEAD:vendor/osa-k"),
                     ("review_prompts", "HEAD:vendor/review-prompts")):
        result = subprocess.run(["git", "--no-lazy-fetch", "-C", ROOT, "rev-parse",
                                 "--verify", ref], text=True, capture_output=True)
        values[key] = result.stdout.strip() if not result.returncode else None
    return values


def links(pairs):
    for source, target in pairs:
        stage = LINK_CAPABILITIES.get(target.name, "local")
        if not target.is_symlink() or target.resolve() != source or not source_available(source):
            yield Finding(stage, target.name, f"{target}: run setup from {ROOT}")


class Workstation:
    def __init__(self, bindir):
        self.bindir = bindir
        self.tools = {}

    def tool(self, name):
        if name not in self.tools:
            self.tools[name] = dict(path=shutil.which(name))
        return self.tools[name]["path"]

    @cached_property
    def installation(self):
        issues = list(links(personal_links(Path.home(), self.bindir)))
        command = self.tool("ori")
        if not command or Path(command).resolve() != ROOT / "bin/ori":
            issues.append(Finding("local", "ori", f"ori resolves to {command or 'nothing'}; "
                                  f"put {self.bindir} first on PATH"))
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
            self.tools[name]["version"] = result.stdout.strip()
            if result.returncode:
                issues.append(Finding("local", name, reason))
        return issues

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
        try:
            load_config(config_path())
        except (OSError, ValueError, KeyError) as exc:
            return [Finding("check", "host configuration", str(exc))]
        return []
