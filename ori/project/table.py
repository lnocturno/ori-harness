"""Present project capabilities separately from host checks."""

from ori.ui.console import console, context, text
from ori.ui.status import outcome
from ori.ui.table import grid


def display(result):
    out = console()
    if "projects" in result:
        context(out, ("Projects", str(len(result["projects"]))), ("", outcome(result["status"])))
        for label, revision in result["checkout"].items():
            out.print(text(f"{label}  {revision or 'unknown'}", "muted"))
        rows = [(name, outcome(row["status"]), row.get("repository", "—"))
                for name, row in result["projects"].items()]
        if rows:
            out.print(grid(("Project", "Status", "Repository"), rows, width=out.width))
        problems = {}
        for name, row in result["projects"].items():
            for error in row["errors"]:
                problems.setdefault(error, []).append(name)
        for error, names in problems.items():
            label = "All projects" if len(names) == len(rows) else ", ".join(names)
            out.print(text(f"{label}  {error}", "warning"), soft_wrap=True)
        return

    context(out, ("Project", result["project"]), ("Base", result["base_branch"]),
            ("Forge", result["forge"]), ("", outcome(result["status"])))
    out.print(text(result["repository"], "label"))
    if "project_dir" in result:
        out.print(text(result["project_dir"], "muted"))
    prefix = result["branch_prefix"] or "unset (use --branch-prefix when binding)"
    out.print(text(f"Branch prefix  {prefix}"))
    for detail in result["details"]:
        out.print(text(detail))
    entries = [(name, outcome(item["status"])) for name, item in result["readiness"].items()]
    out.print(grid(("Capability", "Status"), entries, width=out.width))
    for error in result["errors"]:
        out.print(text(error, "warning"))
