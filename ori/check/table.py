"""Render project and static analysis previews from the same public plan."""

import shlex

from rich.text import Text

from ori.ui.console import console, context, text
from ori.ui.table import grid, grouped


def action(row):
    cell = text(row["action"])
    if "lint" in row:
        cell = Text("\n").join(text(name) for name in row["lint"])
    if "argv" in row:
        cell = text(shlex.join(row["argv"]))
    detail = row.get("config") or row.get("template")
    if detail:
        cell.append("\n")
        cell.append_text(text(detail, "muted"))
    return cell


def checks(out, plan):
    rows = plan["plan"]
    ready = sum(not row["after"] for row in rows)
    files = plan["changed_files"]
    changes = "Empty diff" if not files else f"{files} file" + ("s" if files != 1 else "")
    context(out, ("Base", plan["base"][:8]), ("Changes", changes),
            ("Stages", str(len(rows))), ("Can start immediately", str(ready)))
    groups = {name.title(): [] for name in ("lint", "build", "test")}
    for row in rows:
        groups[row["group"].title()].append((row["name"], action(row), row["after"] or "—"))
    out.print(grouped(("Stage", "Action", "Requires"), groups, width=out.width))


def scans(out, plan):
    rows = [row for row in plan["plan"] if row["group"] == "analysis"]
    selection = "All enabled" if plan["scope"] == "osak" else "Selected only"
    context(out, ("Analyzers", str(len(rows))), ("Selection", selection), ("File scope", "Full"))
    headers = ["Analyzer", "Analysis", "Requires"]
    if "osa_k" in plan:
        targets = ", ".join(name if name == kind else f"{name} ({kind})"
                            for name, kind in plan["targets"].items())
        context(out, ("OSA-K", plan["osa_k"][:8]), ("Config", plan["config"]), ("Targets", targets))
        headers.extend(("Inputs", "Max jobs"))
    inputs = {"source": "Tracked sources", "kbuild": "Kbuild", "compilation": "Compiler commands"}
    cells = []
    for row in rows:
        values = [row["name"], row["action"], row["after"] or "—"]
        if "family" in row:
            targets = ", ".join(row["targets"]) or inputs[row["family"]]
            values.extend((targets, str(row["max_jobs"] or "—")))
        cells.append(values)
    out.print(grid(headers, cells, width=out.width, right=(4,)))
    for stage in plan["plan"]:
        if stage["group"] == "preparation":
            readers = ", ".join(row["name"] for row in rows if row["after"] == stage["name"])
            out.print()
            out.print(text(stage["name"], "label"), text(stage["action"]), "·",
                      text("Used by", "muted"), text(readers))


def display(plan):
    out = console()
    analysis = plan["scope"] != "check"
    title = "Static analysis" if analysis else "Project checks"
    revision = plan["snapshot"][:8]
    if not plan["snapshot"].startswith(plan["ref"]):
        revision += "  " + plan["ref"]
    if plan["worktree"]:
        revision += " + worktree"
    context(out, ("", f"{plan['project']} · {title}"), ("Revision", revision))
    if analysis:
        scans(out, plan)
    else:
        checks(out, plan)
    if sum(not row["after"] for row in plan["plan"]) > 1:
        out.print()
        out.print(text("Independent stages run in parallel.", "muted"))
