"""Parse raw evidence with the pinned SCST runner only on the worker."""

import json
import re
import sys
from pathlib import Path


def parse(directory, suites):
    from run import analyse, kernel_diagnostics

    directory = Path(directory)
    for name in ("dmesg.log", "console.log"):
        lines = (directory.parent / name).read_text(errors="replace").splitlines()
        if name == "console.log":
            # Ignore userspace journal output, as in SCST's VM controller.
            lines = [line for line in lines if not re.match(
                r"^\[\s*\d+\.\d+\]\s+[^\s\[]+\[\d+\]:", line)]
        if events := kernel_diagnostics(lines):
            raise ValueError(f"{name}: {events[0][:400]}")
        if any("SCST_KUNIT_RETAINED:" in line for line in lines):
            raise ValueError(f"{name}: retained KUnit fixture")
    messages = (directory / "messages.log").read_text(errors="replace").splitlines()
    documents = {suite: (directory / "ktap" / f"{suite}.ktap").read_text(errors="replace")
                 for suite in suites}
    tests, _ = analyse(documents, suites, messages)
    return tests


if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd() / "scripts/kunit"))
    print(json.dumps(parse(**json.load(sys.stdin))))
