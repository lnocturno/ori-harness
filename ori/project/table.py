"""Present local checkout state and readiness independently of SSH hosts."""

from pathlib import Path

from rich.table import Table

from ori.ui.console import console, context, link, text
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


def path(value):
    location = Path(value).absolute()
    home = Path.home()
    label = "~" / location.relative_to(home) if location.is_relative_to(home) else location
    return link(text(label, "link"), location.as_uri())


def section(out, heading, fields):
    out.print(text(heading, "heading"))
    view = Table.grid(padding=(0, 2))
    view.add_column(min_width=16)
    view.add_column()
    for key, value in fields:
        if value:
            view.add_row(text(key, "muted"), text(value) if isinstance(value, str) else value)
    out.print(view)
    out.print()


def forge(row):
    return {"github": "GitHub", "gitlab": "GitLab"}.get(row.get("forge"), row.get("forge", "—"))


def automation(row):
    review = row.get("review", "off")
    fix = "on" if row.get("autofix") else "off"
    return (review if row.get("supports_review") or review != "off" else "—",
            fix if row.get("supports_autofix") or fix == "on" else "—")


def show(row):
    out = console()
    title = row["project"]
    if row.get("audit_only"):
        title += "  ·  Audit only"
    else:
        title += "  ·  " + forge(row)
    if row.get("adapter"):
        title += "  ·  " + row["adapter"] + " adapter"
    location = [("Repository", path(row["repository"])), ("Origin", row.get("origin"))]
    if row.get("project_dir"):
        location.append(("Adapter", path(row["project_dir"])))
    if row.get("registered") is False:
        location.append(("Registration", "Unregistered"))
    if row.get("ref") and row["ref"] != row.get("base_branch"):
        location.append(("Registered ref", row.get("ref")))
    if row.get("guide"):
        location.append(("Guide", path(row["guide"])))
    section(out, title, location)
    if row.get("audit_only"):
        return
    section(out, "Development", [
        ("Base branch", row["base_branch"]), ("Branch prefix", row["branch_prefix"]),
        ("Workflows", ", ".join(row["capabilities"])), ("Lint", ", ".join(row.get("lint", []))),
        ("Report language", row["report_language"]),
        ("Review language", row.get("review_language")),
        ("Project skills", ", ".join(row.get("skills", []))),
    ])
    if "registered" in row:
        review, fix = automation(row)
        if review != "—" or fix != "—":
            scope = {"all": "All requests, including mine", "others": "Other authors", "off": "Off"}
            backlog = "Include" if row.get("review_existing") else "Skip"
            section(out, "Automation", [
                ("Auto review", scope.get(review)),
                ("Existing requests", backlog if review in ("all", "others") else None),
                ("Autofix", fix.title() if fix != "—" else None),
            ])


def errors(out, projects):
    for name, row in projects.items():
        if "error" in row:
            out.print(text(f"{name}  {row['error']}", "warning"), soft_wrap=True)


def list_projects(result):
    out = console()
    projects = result["projects"]
    context(out, ("Registered projects", str(len(projects))))
    rows = []
    for name, row in projects.items():
        settings = ("?", "?") if "error" in row else automation(row)
        rows.append((name, forge(row), row.get("adapter", "?"), *settings, path(row["repository"])))
    if rows:
        out.print(grid(("Project", "Forge", "Adapter", "Auto review", "Autofix", "Repository"),
                       rows, width=out.width))
    errors(out, projects)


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


def skills(result):
    out = console()
    items = result["skills"]
    context(out, ("Project", result["project"]), ("Skills", str(len(items))),
            ("Installed", str(sum(item["state"] == "installed" for item in items))))
    groups = {}
    for item in items:
        name = link(text(item["name"], "link"), Path(item["path"]).as_uri())
        state = item["state"]
        badge = text(state, "ready" if state == "installed" else "blocked")
        groups.setdefault(item["group"], []).append((name, badge, item["description"] or "—"))
    for name, rows in groups.items():
        out.print(grid((name, "Installation", "Description"), rows, width=out.width))
        out.print()
    for name, detail in result["errors"].items():
        out.print(text(f"{name}  {detail}", "warning"))
