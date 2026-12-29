"""Describe worker lint commands and their prerequisites."""

import os
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

RUFF_VERSION = "0.12.8"


def relative(path):
    return (isinstance(path, str) and bool(path.strip()) and not Path(path).is_absolute()
            and ".." not in Path(path).parts and bool(Path(path).parts) and "\0" not in path)


@dataclass(frozen=True)
class Ruff:
    config: str | None
    version: str
    include: tuple[str, ...]

    @classmethod
    def parse(cls, table):
        if not isinstance(table, dict) or table.keys() - {"config", "version", "include"}:
            raise ValueError("expected [lint.ruff] with optional config, version and include")
        version = table.get("version", RUFF_VERSION)
        include = table.get("include", [])
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
            raise ValueError("expected a pinned lint.ruff.version")
        if "config" in table and not relative(table["config"]):
            raise ValueError("expected a repository-relative lint.ruff.config")
        if not isinstance(include, list) or not all(map(relative, include)):
            raise ValueError("expected lint.ruff.include to list repository-relative patterns")
        return cls(table.get("config"), version, tuple(include))

    def files(self, root, paths):
        return sorted(
            path for path in paths
            if (path.endswith(".py") or any(fnmatchcase(path, p) for p in self.include))
            and (root / path).is_file()
        )

    def command(self, root, paths):
        config = (root / self.config if self.config else
                  root.parent / "ruff.toml")
        return [
            "uvx", "--from", f"ruff=={self.version}", "ruff", "check", "--no-cache",
            "--config", str(config), "--", *paths,
        ]


@dataclass(frozen=True)
class LintPlan:
    tools: tuple[str, ...]
    scripts: tuple[tuple[str, str], ...]
    diff_scripts: tuple[tuple[str, str], ...]
    ruff: Ruff | None
    unset_env: tuple[str, ...]

    @classmethod
    def parse(cls, table):
        if not isinstance(table, dict):
            raise ValueError("expected a [lint] table")
        if unknown := table.keys() - {"scripts", "diff_scripts", "ruff", "unset_env", "tools"}:
            raise ValueError(f"unsupported lint settings: {sorted(unknown)}")
        tools = table.get("tools", [])
        if not isinstance(tools, list) or not all(relative(t) and "/" not in t for t in tools):
            raise ValueError("expected command names in lint.tools")
        scripts = table.get("scripts", {})
        diff_scripts = table.get("diff_scripts", {})
        for key, entries in (("scripts", scripts), ("diff_scripts", diff_scripts)):
            if not isinstance(entries, dict) or not all(
                name.strip() and relative(path) for name, path in entries.items()
            ):
                raise ValueError(f"expected [lint.{key}] with names and repository-relative paths")
        if duplicates := scripts.keys() & diff_scripts.keys():
            raise ValueError(f"duplicate lint scripts: {sorted(duplicates)}")
        unset = table.get("unset_env", [])
        if not isinstance(unset, list) or not all(
            isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) for key in unset
        ):
            raise ValueError("expected environment variable names in lint.unset_env")
        ruff = Ruff.parse(table["ruff"]) if "ruff" in table else None
        return cls(tuple(tools), tuple(scripts.items()), tuple(diff_scripts.items()), ruff,
                   tuple(unset))

    @property
    def required_tools(self):
        return (*self.tools, "uvx") if self.ruff else self.tools

    @property
    def names(self):
        names = ["git diff --check"]
        names.extend(name for name, _ in self.scripts)
        names.extend(f"{name} (diff)" for name, _ in self.diff_scripts)
        if self.ruff:
            names.append("python-ruff")
        return names

    def check(self, root, problems, details):
        scripts = self.scripts + self.diff_scripts
        check_executables(root, (script for _, script in scripts), problems)
        if self.ruff and self.ruff.config and not (root / self.ruff.config).is_file():
            problems.append(f"missing Ruff configuration: {root / self.ruff.config}")
        details.append("Configured lint: " + ", ".join(self.names))

    def wrappers(self, root, base):
        commands = [(name, [str(root / script)]) for name, script in self.scripts]
        commands.extend((f"{name} (diff)", [str(root / script), base])
                        for name, script in self.diff_scripts)
        return commands


def check_executables(root, paths, problems):
    for path in paths:
        script = root / path
        if not script.is_file() or not os.access(script, os.X_OK):
            problems.append(f"missing or non-executable script: {script}")
