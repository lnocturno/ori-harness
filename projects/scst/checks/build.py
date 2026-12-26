"""SCST module identity and terminal make diagnostics."""

import re

CORE = "scst/src/scst.ko"


def make_failure(directory, status, target):
    failure = re.compile(rf"make: \*\*\* \[.*: {target}\] Error [12]$")
    with (directory / "console.log").open(errors="replace") as stream:
        if status != 2 or not any(failure.match(line) for line in stream):
            raise ValueError(f"missing SCST build failure for {target}")
    return {"failed_target": target}
