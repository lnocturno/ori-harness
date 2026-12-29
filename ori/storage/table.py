"""Show project totals, with a vertical breakdown for paths and narrow screens."""

from ori.storage.cli import CATEGORIES
from ori.ui.console import console, path, text
from ori.ui.table import grid

HEADERS = ("Project", "Journal", "Runs", "Check", "OSA-K", "Cache", "Total")


def size(value):
    if value is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024:
            return f"{round(value, 1):g} {unit}"
        value /= 1024
    return f"{value:.1f} PiB"


def compact(out, result):
    rows = []
    for item in result["projects"]:
        cells = [size(item[k]) if item[k] != 0 else "—" for k in CATEGORIES]
        rows.append((item["project"], *cells, size(item["bytes"])))
    sections = [len(rows)] if rows else []
    if "shared" in result:
        rows.append(("Shared", *([""] * len(CATEGORIES)), size(result["shared"]["bytes"])))
    rows.append(("Total", *([""] * len(CATEGORIES)), size(result["bytes"])))
    widths = [max(map(len, column)) for column in zip(HEADERS, *rows)]
    if sum(widths) + len(widths) - 1 > out.width:
        return False
    out.print(grid(HEADERS, rows, right=range(1, len(HEADERS)), sections=sections, width=out.width))
    return True


def breakdown(out, items, total):
    rows, sections = [], []
    for item in items:
        if rows:
            sections.append(len(rows))
        rows.append((item.get("project", "Shared"), size(item["bytes"])))
        if "paths" in item:
            for entry in item["paths"]:
                rows.append((text("  ") + path(entry["path"]), size(entry["bytes"])))
        elif "project" in item:
            for key, label in zip(CATEGORIES, HEADERS[1:]):
                if item[key] != 0:
                    rows.append((text(f"  {label}"), size(item[key])))
    if rows:
        sections.append(len(rows))
    rows.append(("Total", size(total)))
    out.print(grid(("Project", "Disk"), rows, right=(1,), width=out.width, sections=sections))


def display(result):
    out = console()
    items = list(result["projects"])
    if "shared" in result:
        items.append(result["shared"])
    if (not result["projects"] and result["bytes"] == 0
            and not result.get("shared", {}).get("paths")):
        scope = f" for {result['project']}" if result["project"] else ""
        out.print(text("No local storage" + scope, "muted"))
        return
    if (items and "paths" in items[0]) or not compact(out, result):
        breakdown(out, items, result["bytes"])
    if result["errors"]:
        out.print(text("Incomplete disk usage", "warning"))
    for error in result["errors"]:
        out.print(text(error, "warning"))
