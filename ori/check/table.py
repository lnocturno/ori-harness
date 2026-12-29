"""Render project and static analysis previews from the same public plan."""

import shlex

from rich.table import Table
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


def revision(ref, commit):
    if ref and not commit.startswith(ref):
        return f"{ref}  {commit[:8]}"
    return commit[:8]


def source_details(out, plan):
    view = Table.grid(padding=(0, 2))
    view.add_column(style="muted")
    view.add_column()
    ref = plan["ref"]
    if ref in (None, "HEAD"):
        name = f"{plan['branch'] or 'detached'}  {plan['head'][:8]}"
        if ref is None:
            state = "clean" if plan["snapshot"] == plan["head"] else "includes local changes"
            source = f"Worktree  {name}  ·  {state}"
        else:
            source = f"HEAD  {name}"
    else:
        source = "Revision  " + revision(ref, plan["head"])
    view.add_row("Source", text(source, "label"))
    if "base" in plan:
        base = revision(plan["base_ref"], plan["base"])
        if "base_branch" in plan:
            base += f"  ·  merge base with {plan['base_branch']}"
        view.add_row("Base", text(base))
        count = plan["changed_files"]
        changes = "Empty diff" if not count else f"{count} file" + ("s" if count != 1 else "")
        view.add_row("Changes", changes)
    out.print(view)
    out.print()


def checks(out, plan):
    rows = plan["plan"]
    ready = sum(not row["after"] for row in rows)
    context(out, ("Stages", str(len(rows))), ("Can start immediately", str(ready)))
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
    out.print(text(f"{plan['project']} · {title}", "heading"))
    source_details(out, plan)
    if analysis:
        scans(out, plan)
    else:
        checks(out, plan)
    if sum(not row["after"] for row in plan["plan"]) > 1:
        out.print()
        out.print(text("Independent stages run in parallel.", "muted"))
