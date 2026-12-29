"""Local storage inventory with links to the measured locations."""

from ori.ui.console import console, context, path, text
from ori.ui.table import grid, grouped


def size(value):
    if value is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f} {unit}" if unit != "B" else f"{value} B"
        value /= 1024
    return f"{value:.1f} TiB"


def display(result):
    out = console()
    context(out, ("Local disk usage", size(result["bytes"])), ("Project", result["project"]))
    groups = {}
    for item in result["stores"]:
        groups.setdefault(item["group"], []).append(
            (item["name"], size(item["bytes"]), path(item["path"])))
    if groups:
        out.print(grouped(("Store", "Disk", "Location"), groups, width=out.width))
        out.print()
    rows = []
    for item in result["reports"]:
        day = item["latest"]
        rows.append((item["project"], "Check" if item["scope"] == "check" else "OSA-K",
                     item["runs"], item["repair_packs"], size(item["bytes"]),
                     f"{day[:4]}-{day[4:6]}-{day[6:]}", path(item["path"])))
    if rows:
        headers = ("Project", "Reports", "Runs", "With packs", "Disk", "Latest", "Location")
        out.print(grid(headers, rows, right=(2, 3, 4), width=out.width))
        out.print(text("Default report locations · ori host stats --runs", "muted"))
    else:
        out.print(text("No runs in default report locations.", "muted"))
    for error in result["errors"]:
        out.print(text(error, "warning"))
