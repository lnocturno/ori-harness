"""Named checkout commands and the evidence they produce."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

WARN = re.compile(r"(?:\bwarning\s*:|\[-W[\w=-]+\]|pahole.*version.*mismatch)", re.I)


def build_warnings(log):
    with log.open(errors="replace") as stream:
        return sum(bool(WARN.search(line)) for line in stream)


def unittest_count(directory, status=0):
    """Match one unittest result. Buffered stdout may follow the stderr footer."""
    pattern = re.compile(r"Ran (\d+) tests? in [0-9]+(?:\.[0-9]+)?s")
    count = None
    with (directory / "console.log").open(errors="replace") as stream:
        lines = (line.strip() for line in stream if line.strip())
        for line in lines:
            match = pattern.fullmatch(line)
            if not match:
                continue
            footer = next(lines, "")
            if count is not None or not int(match[1]):
                raise ValueError("ambiguous or empty unittest result")
            if status == 0:
                if footer != "OK":
                    raise ValueError("missing clean unittest verdict")
            elif (not isinstance(status, int) or not 0 < status < 128
                  or not re.fullmatch(r"FAILED \((?:failures|errors|unexpected successes)="
                                      r"[1-9]\d*(?:, [a-z ]+=\d+)*\)", footer)):
                raise ValueError("missing confirmed unittest failure")
            count = int(match[1])
    if not count:
        raise ValueError("missing unittest result")
    return count


def unittest_result(directory, status, snapshot):
    return {"tests": unittest_count(directory, status)}


@dataclass(frozen=True)
class CommandHooks:
    """Declared project hooks. Verification runs again outside the worker."""

    verify: Callable[[Path, int, str], dict] = unittest_result
    collect: Callable[[Path, Path, int | None], None] | None = None
    packages: tuple[str, ...] = ()
    probe: Callable[[dict], None] | None = None
    checkout_probe: Callable[[Path, dict], dict] | None = None


@dataclass(frozen=True)
class Command:
    argv: list[str]
    tools: list[str] = field(default_factory=list)
    component: str = "test"
    env: dict[str, str] = field(default_factory=dict)
    max_jobs: int | None = None
    hooks: CommandHooks = CommandHooks()
    description: str = ""

    @property
    def required_tools(self):
        executable = self.argv[0]
        return set(self.tools) | ({executable} if "/" not in executable else set())

    def environment(self, base, run):
        return {**base, **self.env}

    def result(self, directory, status, snapshot):
        if type(status) is not int or not 0 <= status < 128:
            raise ValueError("missing project command exit status")
        if self.component == "build":
            return {"warnings": build_warnings(directory / "console.log")}
        result = self.hooks.verify(directory, status, snapshot)
        if not isinstance(result, dict):
            raise ValueError("expected structured project command evidence")
        return result
