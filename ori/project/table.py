"""Present local checkout state and readiness independently of SSH hosts."""

from ori.ui.console import console, context, text
from ori.ui.status import mark, outcome, ratio
from ori.ui.table import Row, comparison, grid

CAPABILITIES = ("dev", "series", "lint", "check", "merge", "review", "publish")


def overview(out, projects):
    rows = []
    counts = {key: [] for key in CAPABILITIES}
    for name, row in projects.items():
        cells = []
        for key in CAPABILITIES:
            state = row["readiness"].get(key)
            if state:
                counts[key].append(state)
                cells.append(mark(state))
            elif "capabilities" not in row:
                cells.append(mark("UNKNOWN"))
            else:
                cells.append(text("—", "muted"))
        label = f"{name} (audit)" if row.get("audit_only") else name
        rows.append(Row(label, cells, mark(row["status"])))
    totals = [ratio(values.count("READY"), len(values)) if values else text("—", "muted")
              for values in counts.values()]
    rows.append(Row("Ready", totals, section=True))
    comparison(out, "Project", [key.title() for key in CAPABILITIES], rows, summary="Status")


def focused(out, row):
    out.print(text(row["repository"], "label"))
    if row.get("audit_only"):
        out.print(text("Audit only", "muted"))
    cells = [(key.title(), mark(state, full=True)) for key, state in row["readiness"].items()]
    if cells:
        out.print(grid(("Capability", "Status"), cells, width=out.width))


def problems(out, projects):
    groups = {}
    for name, row in projects.items():
        for issue in row["issues"]:
            key = (issue["stage"], issue["state"], issue["detail"])
            groups.setdefault(key, {})[name] = issue["affected"]
    if not groups:
        return
    out.print()
    rows = []
    for (stage, state, detail), impacts in groups.items():
        scope = "All" if len(impacts) == len(projects) > 1 else ", ".join(impacts)
        affected = set().union(*impacts.values())
        label = ", ".join(key for key in CAPABILITIES if key in affected) or stage
        rows.append((scope, "All" if stage == "local" else label, mark(state),
                     text(detail, "warning")))
    out.print(grid(("Projects", "Affected", "", "Problem"), rows, width=out.width))


def extended(out, result):
    out.print()
    out.print(text("Installation", "heading"))
    out.print(text(result["bin_dir"]))
    for label, revision in result["checkout"].items():
        out.print(text(f"{label}  {revision or 'unknown'}", "muted"))
    tools = [(name, item.get("version", ""), item["path"] or "missing")
             for name, item in sorted(result["tools"].items())]
    if tools:
        out.print(grid(("Tool", "Version", "Path"), tools, width=out.width))
    for name, row in result["projects"].items():
        out.print()
        out.print(text(f"{name}  {row['repository']}", "label"))
        if row.get("project_dir"):
            out.print(text(row["project_dir"], "muted"))
        if row.get("revision"):
            out.print(text(f"{row['ref']}  {row['revision']}", "muted"))
        for detail in row.get("details", ()):
            out.print(text(detail))


def doctor(result):
    out = console()
    if "errors" in result:
        for error in result["errors"]:
            out.print(text(error, "blocked"))
        return
    projects = result["projects"]
    title = (("Project", next(iter(projects))) if result["focused"]
             else ("Projects", str(len(projects))))
    context(out, title, ("", outcome(result["status"])))
    if result["focused"]:
        focused(out, next(iter(projects.values())))
    elif projects:
        overview(out, projects)
    problems(out, projects)
    if "checkout" in result:
        extended(out, result)


def tracking(row):
    if not row["upstream"]:
        return text("unset", "muted")
    ahead, behind = row["ahead"], row["behind"]
    if ahead is None:
        return text("missing", "warning")
    if ahead and behind:
        return text(f"ahead {ahead}, behind {behind}", "warning")
    if ahead or behind:
        return text(f"ahead {ahead}" if ahead else f"behind {behind}", "warning")
    return text("synced", "ready")


def errors(out, projects):
    for name, row in projects.items():
        if "error" in row:
            out.print(text(f"{name}  {row['error']}", "warning"), soft_wrap=True)


def status(result):
    out = console()
    projects = result["projects"]
    context(out, ("Projects", str(len(projects))), ("", "Local tracking refs · no fetch"))
    rows = []
    for name, row in projects.items():
        if "error" in row:
            rows.append((name, text("?", "warning"), *["—"] * 5))
            continue
        branch = row["branch"] or text("detached", "warning")
        rows.append((name, branch, (row["head"] or "unborn")[:8], tracking(row),
                     row["changed"], row["untracked"], row["worktrees"]))
    if rows:
        out.print(grid(("Project", "Branch", "HEAD", "Upstream", "Changed", "Untracked",
                        "Worktrees"), rows, right=(4, 5, 6), width=out.width))
    errors(out, projects)
