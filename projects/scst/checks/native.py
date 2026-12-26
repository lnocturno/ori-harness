"""Run the pinned SCST readers in a separate worker process, never during reuse."""

import json
import re
import sys
from pathlib import Path


def inventory(paths, group):
    from inventory import source_suites
    from run import load_composites, module_info, select_modules

    modules = []
    for path in map(Path, paths):
        info = module_info(path)
        root = path.parent / "kunit"
        if path.parent.name == "dev_handlers":
            root /= path.stem.removeprefix("scst_")
        if info["labels"] != source_suites(root.rglob("*.c")):
            raise ValueError(f"{path}: module labels differ from source registrations")
        modules.append(dict(info, path=str(path.resolve())))

    composites = load_composites()
    required = select_modules(modules, [group], composites)
    return dict(modules=modules, order=[item["name"] for item in required],
                composite_labels={group: composites[group]} if group in composites else {})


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
    reader = {"inventory": inventory, "parse": parse}[sys.argv[1]]
    print(json.dumps(reader(**json.load(sys.stdin))))
