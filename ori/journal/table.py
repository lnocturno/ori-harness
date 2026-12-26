"""Present local finding summaries and their decision history."""

from ori.ui.console import console, text
from ori.ui.table import grid


def display(result):
    out = console()
    summary = []
    for row in result["items"]:
        level = row.get("priority") or row["assessment"]
        style = {"high": "blocked", "low": "muted"}.get(level, "")
        summary.append((row["id"], row["project"], row["source"], text(level, style), row["title"]))
    if summary:
        headers = ("ID", "Project", "Source", "Priority", "Title")
        out.print(grid(headers, summary, width=out.width))
    else:
        out.print(text("No matching findings", "muted"))
    for row in result["items"]:
        if "description" not in row:
            continue
        out.print()
        out.print(text(f"{row['id']}  {row['status']}  {row['path']} at {row['base']}", "heading"))
        for line in row["description"].rstrip().splitlines():
            out.print(text(line))
        for note in row["notes"]:
            if note.get("mr") and note["action"] == "found":
                out.print(text(f"{note['mr']} thread {note['thread']} at {note['head']}", "muted"))
            if note["action"] != "found" or note["evidence"]:
                out.print(text(f"{note['action']}  {note['evidence']}".rstrip()))
    if result["next_page"]:
        out.print(text(f"Next page  {result['next_page']}", "muted"))
