"""Display the project summary and identify guest crashes on the serial console."""

import re


def guest_crash(console):
    """A panicking guest may never flush the native KUnit result."""
    details = {}
    with console.open(errors="replace") as stream:
        for line in stream:
            # The serial console and the KUnit reader can interleave a message.
            if "KERNEL:" in line:
                line = "KERNEL:" + line.rpartition("KERNEL:")[2]
            match = re.match(
                r"^(?:\[\s*[\d.]+\]\s*|KERNEL:\s*)(Kernel panic - not syncing:|BUG:|RIP:)\s*(.*)",
                line,
            )
            if match:
                tag, value = match.groups()
                if not re.search(r"\[(?:PASS|FAIL|SKIP|ERROR|CRASH)\]", value):
                    details.setdefault(tag, f"{tag} {value}"[:400])
    return [details[k] for k in ("Kernel panic - not syncing:", "BUG:", "RIP:") if k in details]


def details(row):
    lines = []
    if row.get("kunit"):
        result = row["kunit"]
        if isinstance(result.get("counts"), dict):
            counts = ", ".join(f"{number} {kind}" for kind, number in result["counts"].items())
            lines.append(f"  {result.get('suite_count')} suites, {counts}")
        if result.get("kernel_status") or result.get("module_state"):
            lines.append(
                f"  kernel {result.get('kernel_status')}, module {result.get('module_state')}"
            )
    return lines
