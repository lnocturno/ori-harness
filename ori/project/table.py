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


def tracking(row):
    if not row["upstream"]:
        return text("unset", "muted")
    ahead, behind = row["ahead"], row["behind"]
    if ahead is None:
        return text("missing", "warning")
    if ahead and behind:
        return text(f"↑{ahead} ↓{behind}", "warning")
    if ahead or behind:
        return text(f"ahead {ahead}" if ahead else f"behind {behind}", "warning")
    return text("synced", "ready")


def status(result):
    out = console()
    projects = result["projects"]
    context(out, ("Projects", str(len(projects))),
            ("Monitored", str(sum(p["monitor"] for p in projects.values()))),
            ("Autofix capable", str(sum(p.get("autofix", False) for p in projects.values()))))
    rows = []
    for name, row in projects.items():
        if "error" in row:
            rows.append((name, text("?", "warning"), *["—"] * 6))
            continue
        review = "—"
        if row.get("review"):
            review = ("all" if row["include_own"] else "others") if row["monitor"] else "off"
        changes = []
        if row["changed"]:
            changes.append(f"M{row['changed']}")
        if row["untracked"]:
            changes.append(f"?{row['untracked']}")
        branch = row["branch"] or f"@{(row['head'] or 'unknown')[:8]}"
        if branch != row.get("base_branch", row["ref"]):
            branch = text(branch + "*", "warning")
        rows.append((name, row.get("forge", "audit"), branch, tracking(row),
                     " ".join(changes) or "—", row["worktrees"], review,
                     "yes" if row.get("autofix") else "—"))
    if rows:
        out.print(grid(("Project", "Forge", "Branch", "Upstream", "Changes", "WT",
                        "Review", "Autofix"), rows, right=(4, 5), width=out.width))
    for name, row in projects.items():
        if "error" in row:
            out.print(text(f"{name}  {row['error']}", "warning"), soft_wrap=True)
